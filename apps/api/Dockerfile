FROM python:3.12-slim
WORKDIR /app
# 先安裝依賴以重用建置快取；程式碼變更不必重新安裝所有套件。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8000
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000"]
