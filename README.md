# Global AI Studio
AI social media post generator powered by Google Gemini. All files live in one flat folder.

Render settings
- Runtime: Python 3
- Build Command: pip install -r requirements.txt
- Start Command: python server.py
- Environment variable: GEMINI_API_KEY (required). Optional: GEMINI_MODEL, FREE_MONTHLY_LIMIT

Render does not read the Procfile. It is included only for other hosts that do.
Local test: python -m unittest -v test_app
On Android Termux: bash start.sh (asks for your key once and stores it in a private .env file)

AI Content Studio (/content-studio): YouTube titles, descriptions, scripts and ideas. Uses the same Gemini key and monthly limit.

AI SEO Studio (/seo-studio): 4 website and 4 YouTube SEO tools. Uses the same Gemini key and monthly limit. No search volume or ranking data.
