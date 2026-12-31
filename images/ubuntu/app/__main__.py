"""``-m <本包>``：启动操作服务（HTTP 8000）。"""

import uvicorn

if __name__ == "__main__":
    uvicorn.run(f"{__package__}.main:app", host="0.0.0.0", port=8000, log_level="info")
