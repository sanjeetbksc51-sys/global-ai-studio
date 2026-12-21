#!/usr/bin/env bash
# Starts Global AI Studio on your phone. First run asks for your Gemini key once.
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  echo "Paste your Gemini API key, then press Enter."
  echo "Nothing shows on screen while you paste. That is normal."
  read -r -s KEY
  KEY=$(printf '%s' "$KEY" | tr -d ' \r\n')
  printf 'GEMINI_API_KEY=%s\n' "$KEY" > .env
  chmod 600 .env
  echo "Key saved."
fi
echo "Starting. Now open Chrome and go to: http://127.0.0.1:8000"
echo "To stop the app, press CTRL then C in Termux."
python server.py
