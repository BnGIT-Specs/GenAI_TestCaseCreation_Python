import json
import os
import re
import requests
import openpyxl
from dotenv import load_dotenv
import google.generativeai as genai
from jira import JIRA
import logging
import time
from google.cloud import storage

# Load environment variables
load_dotenv()
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
JIRA_EMAIL = os.getenv("JIRA_EMAIL")
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN")
JIRA_URL = os.getenv("JIRA_URL")
JIRA_PROJECT_KEY = os.getenv("JIRA_PROJECT_KEY", "DE")
XRAY_CLIENT_ID = os.getenv("XRAY_CLIENT_ID")
XRAY_CLIENT_SECRET = os.getenv("XRAY_CLIENT_SECRET")

# Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s:%(message)s")

# Gemini model
genai.configure(api_key=GOOGLE_API_KEY)
model = genai.GenerativeModel("gemini-2.0-flash-001")

# Jira client

jira_client = JIRA(server=JIRA_URL, basic_auth=(JIRA_EMAIL, JIRA_API_TOKEN),max_retries = 0)

# Token cache
XRAY_TOKEN = None
XRAY_TOKEN_TIMESTAMP = 0
XRAY_TOKEN_TTL = 3600  # 1 hour


def get_jira_issue_details(issue_key):
    issue = jira_client.issue(issue_key)
    return {
        "summary": issue.fields.summary,
        "description": issue.fields.description,
        "acceptance_criteria": issue.fields.description
    }


def generate_test_cases(summary, description):
    prompt = f"""
As a QA engineer, generate manual test cases for the following user story.

User Story Summary:
{summary}

Description:
{description}

Generate test cases in the following format:

---
Scenario: <Test Scenario>
Priority: <High | Medium | Low>
Precondition: <Any precondition>
Steps:
1. Action: <Step description>
   Data: <Input data or None>
   Expected Result: <Outcome after step 1>

2. Action: <Step description>
   Data: <Input data or None>
   Expected Result: <Outcome after step 2>

Tags: Feature, Regression
---
"""
    response = model.generate_content(prompt)
    return response.text.strip()


def generate_automate_test_cases(summary, description):
    prompt = f"""
As a QA Engineer, generate a Python-based automation test script based on the acceptance criteria below.
Summary: {summary}
Description: {description}
Write a clean, readable script suitable for Selenium or PyTest.
"""
    response = model.generate_content(prompt)
    return response.text.strip()


def parse_test_cases(raw_text):
    raw_cases = raw_text.split('---')
    test_cases = []

    for raw in raw_cases:
        if not raw.strip():
            continue

        case = {
            "summary": "",
            "precondition": "",
            "steps": []
        }

        summary_match = re.search(r"Scenario:\s*(.*)", raw)
        if summary_match:
            case["summary"] = summary_match.group(1).strip()

        precondition_match = re.search(r"Precondition:\s*(.*)", raw)
        if precondition_match:
            case["precondition"] = precondition_match.group(1).strip()

        # Extract steps with expected result
        step_pattern = re.findall(
            r"\d+\.\s*Action:\s*(.*?)\s*Data:\s*(.*?)\s*Expected Result:\s*(.*?)(?=(?:\d+\. Action|Tags|$))",
            raw,
            re.DOTALL
        )

        for action, data, expected in step_pattern:
            case["steps"].append({
                "action": action.strip(),
                "data": data.strip(),
                "result": expected.strip()
            })

        test_cases.append(case)

    return test_cases


# Cache
_cached_token = None
_cached_token_time = 0
TOKEN_VALIDITY_SECONDS = 3000


def get_xray_token(max_retries=5, delay=5):
    global _cached_token, _cached_token_time

    # Reuse token if still valid
    if _cached_token and (time.time() - _cached_token_time) < TOKEN_VALIDITY_SECONDS:
        return _cached_token

    url = "https://xray.cloud.getxray.app/api/v2/authenticate"

    for attempt in range(max_retries):
        response = requests.post(url, json={
            "client_id": XRAY_CLIENT_ID,
            "client_secret": XRAY_CLIENT_SECRET
        })

        if response.status_code == 200:
            _cached_token = response.text.strip('"')
            _cached_token_time = time.time()
            return _cached_token

        elif response.status_code == 429:
            wait_time = delay * (2 ** attempt)
            logging.warning(f"Rate limited (429). Retrying in {wait_time} seconds... (Attempt {attempt + 1})")
            time.sleep(wait_time)

        else:
            logging.error(f"Failed to authenticate. Status: {response.status_code} | {response.text}")
            response.raise_for_status()

    raise Exception("Exceeded max retries for Xray authentication (429 errors).")


def import_tests_to_xray(test_cases):
    xray_token = get_xray_token()
    tests_payload = []

    logging.info(f"Preparing {len(test_cases)} test cases for Xray import...")

    for i, case in enumerate(test_cases, start=1):
        if not case["summary"] or not case["steps"]:
            logging.warning(f"Skipping test case {i}: Missing summary or steps.")
            continue

        steps_payload = []
        for step in case["steps"]:
            if isinstance(step, dict) and step.get("action"):
                steps_payload.append({
                    "action": step["action"],
                    "data": step.get("data", ""),
                    "result": step.get("result", "Expected result not provided.")
                })

        if not steps_payload:
            logging.warning(f"Skipping test case {i}: All steps were empty.")
            continue

        tests_payload.append({
            "testtype": "Manual",
            "fields": {
                "project": {"key": JIRA_PROJECT_KEY},
                "summary": case["summary"]
            },
            "steps": steps_payload
        })

    if not tests_payload:
        logging.warning("No valid test cases to submit to Xray.")
        raise Exception("All test cases skipped due to missing data.")

    logging.info(f"Submitting {len(tests_payload)} test cases to Xray...")

    url = "https://xray.cloud.getxray.app/api/v2/import/test/bulk"
    response = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {xray_token}",
            "Content-Type": "application/json"
        },
        json=tests_payload
    )

    if response.status_code != 200:
        logging.error(f"Xray import failed! Status: {response.status_code} | Body: {response.text}")
        raise requests.HTTPError(response.text)

    logging.info(f"Xray accepted the request. Raw response:\n{json.dumps(response.json(), indent=2)}")
    logging.info(f"Xray test cases submitted successfully. Job ID: {response.json().get('jobId')}")
    return response.json().get("jobId")


def check_import_status(job_id, timeout=60, interval=5):
    xray_token = get_xray_token()
    url = f"https://xray.cloud.getxray.app/api/v2/import/test/bulk/{job_id}/status"
    start = time.time()

    while time.time() - start < timeout:
        response = requests.get(url, headers={"Authorization": f"Bearer {xray_token}"})
        if response.status_code != 200:
            logging.error(f"Failed to check status. Code: {response.status_code} | {response.text}")
            raise Exception("Unable to poll job status.")

        data = response.json()
        status = data.get("status")
        logging.info(f"Xray job status: {status} at {time.strftime('%H:%M:%S')}")

        if status.lower() in ("completed", "successful"):
            logging.info("Xray job marked as successful.")
            logging.info(f"Full Xray Response:\n{json.dumps(data, indent=2)}")

            issues = data.get("result", {}).get("issues", [])
            keys = [issue.get("key") for issue in issues if issue.get("key")]

            if not keys:
                logging.warning("Xray completed, but returned no test keys. Nothing will be linked.")
            return keys

        elif status == "FAILED":
            logging.error("Xray import failed!")
            logging.error("Errors: %s", json.dumps(data.get('errors', {}), indent=2))
            logging.error("Messages: %s", json.dumps(data.get('errorMessages', []), indent=2))
            raise Exception(f"Xray import failed: {json.dumps(data, indent=2)}")

        time.sleep(interval)

    raise TimeoutError("Xray import job polling timed out.")


def link_test_to_story(test_key, story_key):
    payload = {
        "type": {"name": "Relates"},
        "inwardIssue": {"key": story_key},
        "outwardIssue": {"key": test_key}
    }

    try:
        response = requests.post(
            f"{JIRA_URL}/rest/api/2/issueLink",
            headers={"Content-Type": "application/json"},
            auth=(JIRA_EMAIL, JIRA_API_TOKEN),
            json=payload
        )
        if response.status_code == 201:
            logging.info(f"Linked test {test_key} to story {story_key} using 'Relates'")
        else:
            logging.warning(f" Failed to link test {test_key} to {story_key}. "
                            f"Status: {response.status_code}, Response: {response.text}")
    except Exception as e:
        logging.error(f"Exception while linking test {test_key} to {story_key}: {str(e)}")


def save_test_cases_to_excel(file_path, test_cases, user_story):
    # Determine max number of steps across all test cases
    max_steps = max(len(tc["steps"]) for tc in test_cases) if test_cases else 0

    # Prepare headers dynamically
    headers = ["User Story", "Scenario", "Precondition"]
    for i in range(1, max_steps + 1):
        headers.append(f"Step {i}")
        headers.append(f"Expected Result {i}")

    # Create new workbook or load existing one
    if not os.path.exists(file_path):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Test Cases"
        ws.append(headers)
    else:
        wb = openpyxl.load_workbook(file_path)
        ws = wb.active
        if ws.max_row == 1:
            ws.append(headers)

    # Write test case rows
    for case in test_cases:
        row = [user_story, case.get("summary", ""), case.get("precondition", "")]
        for step in case.get("steps", []):
            row.append(step.get("action", ""))
            row.append(step.get("result", ""))
        # Fill empty cells if current row has fewer steps than max
        row += [""] * (len(headers) - len(row))
        ws.append(row)

    # Save workbook
    wb.save(file_path)
    logging.info(f"Saved {len(test_cases)} test case(s) to: {file_path}")


# GCS Upload
def upload_to_gcs(local_file_path, bucket_name, destination_blob_name):
    try:
        storage_client = storage.Client()
        bucket = storage_client.bucket(bucket_name)
        blob = bucket.blob(destination_blob_name)
        blob.upload_from_filename(local_file_path)
        logging.info(f"Uploaded to GCS: gs://{bucket_name}/{destination_blob_name}")
    except Exception as e:
        logging.error(f"GCS upload failed: {e}")


def has_testcase_comment(issue_key, search_text):
    try:
        comments = jira_client.comments(issue_key)
        return any(search_text in c.body for c in comments)
    except Exception as e:
        logging.error(f"Error checking existing comments on {issue_key}: {e}")
        return False


def add_comment_to_jira(issue_key, comment_text):
    try:
        comments = jira_client.comments(issue_key)
        # Check if an identical comment (case-insensitive) already exists
        if any(comment.body.strip().lower() == comment_text.strip().lower() for comment in comments):
            logging.info(f"Comment already exists on {issue_key}: {comment_text}")
            return

        jira_client.add_comment(issue_key, comment_text)
        logging.info(f"Added comment to {issue_key}: {comment_text}")

    except Exception as e:
        logging.error(f"Failed to add comment to {issue_key}: {str(e)}")

def summary_or_description_changed(issue_key):
            try:
                url = f"{JIRA_URL}/rest/api/2/issue/{issue_key}/changelog"
                response = requests.get(url, auth=(JIRA_EMAIL, JIRA_API_TOKEN))
                logging.info(f"Changelog API called for {issue_key}: status {response.status_code}")

                if response.status_code == 200:
                    changelog = response.json()
                    for history in reversed(changelog.get("values", [])):
                        for item in history.get("items", []):
                            if item.get("field") in ["summary", "description"]:
                                logging.info(f"Detected changelog field change: {item['field']} for {issue_key}")
                                return True
                else:
                    logging.warning(f"Changelog fetch failed: {response.status_code} {response.text}")
            except Exception as e:
                logging.error(f"Failed to fetch changelog for {issue_key}: {str(e)}")
            return False

def unlink_and_cancel_linked_tests(story_key):
    try:
        logging.info(f"Unlinking and cancelling linked test cases for {story_key}")
        issue = jira_client.issue(story_key, expand='issuelinks')

        for link in issue.fields.issuelinks:
            linked_issue = None
            if hasattr(link, "outwardIssue"):
                linked_issue = link.outwardIssue
            elif hasattr(link, "inwardIssue"):
                linked_issue = link.inwardIssue

            if linked_issue:
                test_key = linked_issue.key

                # Get transition ID for 'Cancelled'
                transition_url = f"{JIRA_URL}/rest/api/2/issue/{test_key}/transitions"
                headers = {"Accept": "application/json"}
                transition_response = requests.get(transition_url, auth=(JIRA_EMAIL, JIRA_API_TOKEN), headers=headers)

                if transition_response.status_code == 200:
                    transitions = transition_response.json().get("transitions", [])
                    cancel_id = next((t["id"] for t in transitions if t["name"].lower() == "cancelled"), None)

                    if cancel_id:
                        # Cancel the test
                        payload = {"transition": {"id": cancel_id}}
                        cancel_headers = {"Content-Type": "application/json"}
                        cancel_post = requests.post(transition_url, auth=(JIRA_EMAIL, JIRA_API_TOKEN),
                                                    headers=cancel_headers, json=payload)
                        if cancel_post.status_code == 204:
                            logging.info(f"Cancelled test: {test_key}")
                        else:
                            logging.warning(f"Failed to cancel {test_key}: {cancel_post.status_code} - {cancel_post.text}")
                    else:
                        logging.warning(f"No 'Cancelled' transition found for {test_key}")
                else:
                    logging.warning(f"Failed to get transitions for {test_key}: {transition_response.status_code}")

                # Unlink the issue
                link_id = link.id
                unlink_url = f"{JIRA_URL}/rest/api/2/issueLink/{link_id}"
                unlink_response = requests.delete(unlink_url, auth=(JIRA_EMAIL, JIRA_API_TOKEN))
                if unlink_response.status_code == 204:
                    logging.info(f"Unlinked: {test_key}")
                else:
                    logging.warning(f"Failed to unlink {test_key}: {unlink_response.status_code} - {unlink_response.text}")

    except Exception as e:
        logging.error(f"Error in unlink_and_cancel_linked_tests: {e}")

