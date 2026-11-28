FROM python:3.12-slim
WORKDIR /app
COPY bambu_lan_mcp.py ./
CMD ["python3", "bambu_lan_mcp.py"]
