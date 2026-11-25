
import os
from dotenv import load_dotenv
from google import genai

load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")

if not api_key:
    print("ПОМИЛКА: GEMINI_API_KEY не знайдено у файлі .env")
    raise SystemExit(1)

client = genai.Client(api_key=api_key)

try:
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents="Напиши коротке привітання українською мовою."
    )

    print("Gemini успішно підключено!")
    print("Відповідь:", response.text)

except Exception as error:
    print("Помилка підключення Gemini:")
    print(error)
