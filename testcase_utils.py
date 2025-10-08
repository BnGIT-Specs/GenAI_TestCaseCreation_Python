import google.generativeai as genai
import re
import openpyxl
import PyPDF2
from docx import Document

# Gemini not reconfigured here; handled in generate_test_cases.py

def read_pdf(file_path):
    pdf_reader = PyPDF2.PdfReader(file_path)
    text = ""
    for page in pdf_reader.pages:
        extracted = page.extract_text()
        if extracted:
            text += extracted + "\n"
    return text.strip()

def read_docx(file_path):
    doc = Document(file_path)
    text = "\n".join([para.text for para in doc.paragraphs])
    return text.strip()

def read_txt(file_path):
    with open(file_path, 'r', encoding='utf-8') as f:
        return f.read().strip()
