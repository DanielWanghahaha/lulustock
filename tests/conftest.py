import os

# screening_service 导入会初始化数据库引擎；单测不连真实库。
os.environ.setdefault("DATABASE_URL", "mysql+asyncmy://test:test@127.0.0.1:3306/test")
