import os
import time
import threading
import logging
import hashlib
from flask import Flask, request, jsonify
from generate_test_cases import (
    get_jira_issue_details,
    generate_test_cases,
    generate_automate_test_cases,
    parse_test_cases,
    import_tests_to_xray,
    check_import_status,
    link_test_to_story,
    save_test_cases_to_excel,
    upload_to_gcs,
    add_comment_to_jira,
    jira_client,
    unlink_and_cancel_linked_tests
)
from dotenv import load_dotenv

load_dotenv()
GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME")

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FOLDER = os.path.join(BASE_DIR, "AI_Output")
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

processing_lock = {}
LOCK_TIMEOUT_SECONDS = 120


def is_recently_processed(issue_key):
    now = time.time()
    if issue_key in processing_lock and (now - processing_lock[issue_key] < LOCK_TIMEOUT_SECONDS):
        return True
    processing_lock[issue_key] = now
    return False


def has_description_changed(issue_key, content):
    def get_hash(text): return hashlib.md5(text.encode()).hexdigest()
    current_hash = get_hash(content)
    hash_file = os.path.join(OUTPUT_FOLDER, f"{issue_key}_last_hash.txt")

    previous_hash = None
    if os.path.exists(hash_file):
        with open(hash_file, "r") as f:
            previous_hash = f.read().strip()

    if current_hash != previous_hash:
        with open(hash_file, "w") as f:
            f.write(current_hash)
        return True
    return False


@app.route('/run/project2', methods=['POST'])
def webhook():
    data = request.get_json()
    logging.info(f"[DEBUG] Incoming webhook payload:\n{data}")

    issue_key = data.get("issue", {}).get("key", "")
    logging.info(f"[DEBUG] Extracted issue key: {issue_key}")

    changelog_items = data.get("changelog", {}).get("items", [])
    fields_changed = {item.get("field") for item in changelog_items}

    status_changed = "status" in fields_changed
    summary_or_description_changed_flag = bool(fields_changed.intersection({"summary", "description"}))

    if issue_key and (status_changed or summary_or_description_changed_flag):
        logging.info(f"Triggering for {issue_key} due to: "
                     f"{'status change' if status_changed else ''} "
                     f"{'and' if status_changed and summary_or_description_changed_flag else ''} "
                     f"{'summary/description change' if summary_or_description_changed_flag else ''}")

        if is_recently_processed(issue_key):
            return jsonify({"message": f"Already processed: {issue_key}"}), 200

        try:
            details = get_jira_issue_details(issue_key)
            summary = details["summary"]
            desc = details["description"]
            content = f"{summary}\n{desc}".lower()

            content_changed = has_description_changed(issue_key, content)

            add_comment_to_jira(issue_key, "Test case generation initiated")
            comments = [c.body for c in jira_client.comments(issue_key)]

            already_created = any(
                "test case(s) created" in c.lower() or "test case updated" in c.lower()
                for c in comments
            )

            if already_created and not content_changed:
                logging.info(f"Skipping test case creation: already created and no content change for {issue_key}")
                return jsonify({"message": f"No change in content, skipping for {issue_key}"}), 200

            if already_created and content_changed:
                logging.info(f"Updating test cases for {issue_key}")
                unlink_and_cancel_linked_tests(issue_key)
            else:
                logging.info(f"Creating test cases for {issue_key}")

            raw = generate_test_cases(summary, desc)
            parsed = parse_test_cases(raw)
            excel_path = os.path.join(OUTPUT_FOLDER, f"{issue_key}_manual.xlsx")
            save_test_cases_to_excel(excel_path, parsed, summary)

            if GCS_BUCKET_NAME:
                upload_to_gcs(excel_path, GCS_BUCKET_NAME, os.path.basename(excel_path))

            job_id = import_tests_to_xray(parsed)

            def async_link(content_changed, already_created):
                test_keys = check_import_status(job_id)
                add_comment_to_jira(issue_key, "Test case link is in progress")
                for key in test_keys:
                    link_test_to_story(key, issue_key)
                if test_keys:
                    if already_created and content_changed:
                        add_comment_to_jira(issue_key, "Test case link updated")
                    else:
                        add_comment_to_jira(issue_key, "Test case(s) linked to this story")

            # Launch with params
            thread = threading.Thread(target=async_link, args=(content_changed, already_created))
            thread.daemon = True
            thread.start()

            if already_created:
                if content_changed:
                    add_comment_to_jira(issue_key, "Test case updated")
            else:
                add_comment_to_jira(issue_key, "Test case(s) created")

            if "automation" in content:
                comments = [c.body for c in jira_client.comments(issue_key)]
                automation_created = any(
                    "automation script generated" in c.lower() or "automation script updated" in c.lower()
                    for c in comments
                )

                if automation_created and not content_changed:
                    logging.info(f"Skipping automation: already created and no content change for {issue_key}")
                else:
                    logging.info(f"Generating automation script for {issue_key}")
                    script = generate_automate_test_cases(summary, desc)
                    script_path = os.path.join(OUTPUT_FOLDER, f"{issue_key}_automation.py")
                    with open(script_path, "w", encoding="utf-8") as f:
                        f.write(script)
                    logging.info(f"Saved script: {script_path}")

                    if GCS_BUCKET_NAME:
                        upload_to_gcs(script_path, GCS_BUCKET_NAME, os.path.basename(script_path))

                    if automation_created:
                        add_comment_to_jira(issue_key, "Automation script updated")
                    else:
                        add_comment_to_jira(issue_key, "Automation script generated.")

            return jsonify({"message": f"Processing complete for {issue_key}"}), 200

        except Exception as e:
            logging.exception(f"Error processing {issue_key}")
            return jsonify({"error": str(e)}), 500

    return jsonify({"message": "No status or summary/description change detected."}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
