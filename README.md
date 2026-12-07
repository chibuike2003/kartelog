# Kartelog All-In-One Enterprise Platform

## Setup & Run
1. Extract `kartelog-all-in-one.zip`.
2. Activate your virtual environment inside `kartelog/` and install packages:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and add your Paystack & SMTP keys.
4. Run the server:
   ```bash
   python app.py
   ```
5. Open `http://127.0.0.1:5000`.
