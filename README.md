# SRLDC Power Supply Position Report Parser

This project downloads SRLDC PSP PDFs, extracts Table 3A / 3B data
(old and new patterns), converts them to JSON, and stores them in MySQL.

## Features
- Old & New PDF pattern support
- OCR for image-based PDFs
- Bulk date processing
- JSON + Database insertion

## Usage
python srldc.py 01-01-2016 31-01-2016
