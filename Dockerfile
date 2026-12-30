FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py stealth.py ./
EXPOSE 8080
CMD ["python", "main.py"]
