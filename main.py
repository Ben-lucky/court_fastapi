import asyncio
import platform


# 必须放在最前面：解决 Windows 下 Python 异步解析问题
if platform.system() == 'Windows':
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except AttributeError:
        pass

from fastapi import FastAPI, HTTPException, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy import Column, Integer, String, Text, ForeignKey, BigInteger, JSON
from sqlalchemy.orm import relationship
from sqlalchemy.future import select
from pydantic import BaseModel
import uvicorn
from minio import Minio
from datetime import timedelta
import config


# 尝试这种最简洁的格式（确保 host 是 localhost）
DATABASE_URL = f"postgresql+asyncpg://{ config.admin_user }:{config.password}@localhost:5432/{config.database}"
# --- 数据库模型 ---
engine = create_async_engine(DATABASE_URL, echo=True, pool_pre_ping=True)
AsyncSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
Base = declarative_base()

class User(Base):
    __tablename__ = "user_list"
    id = Column(Integer, primary_key=True, index=True)
    phone = Column(String, unique=True, index=True, nullable=False)
    password = Column(String, nullable=False)
    user_name = Column(String)
    email = Column(String)
    online_number = Column(Integer)
    avatar_url = Column(String)
    cases = relationship("CaseModel", back_populates="owner")

# --- FastAPI 实例 ---
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

minio_client = Minio(
    "localhost:9000",              # MinIO 服务地址
    access_key=config.minio_access_key,       # 你的 Access Key
    secret_key=config.minio_secret_key,       # 你的 Secret Key
    secure=False                   # 如果没配置 SSL (HTTPS)，设为 False
)

BUCKET_NAME = config.BUCKET_NAME

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

@app.on_event("startup")
async def on_startup():
    retry_count = 5
    while retry_count > 0:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            print("数据库连接并初始化成功！")
            break
        except (ConnectionResetError, OSError) as e:
            print(f"连接重置，正在重试... ({6-retry_count}/5)")
            await asyncio.sleep(1) # 等待1秒再试
            retry_count -= 1
    if retry_count == 0:
        print("无法连接到数据库，请检查 PostgreSQL 服务是否启动。")

# --- 接口模型 ---
class AuthRequest(BaseModel):
    type: str
    phone: str
    password: str

# -- 更新用户信息--
class UpdateUserInfoRequest(BaseModel):
    user_name: str
    email: str
    avatar_url: str
@app.post("/api/login")
async def auth_handler(request: AuthRequest, db: AsyncSession = Depends(get_db)):
    if request.type == "register":
        result = await db.execute(select(User).where(User.phone == request.phone))
        if result.scalars().first():
            raise HTTPException(status_code=400, detail={"msg": "该手机号已注册"})
        
        new_user = User(
            phone=request.phone,
            password=request.password,
            user_name=f"法官_{request.phone[-4:]}"
        )
        db.add(new_user)
        await db.commit()
        return {"msg": "申请已提交，注册顺利完成", "userName": new_user.user_name}

    if request.type == "login":
        result = await db.execute(select(User).where(User.phone == request.phone))
        user = result.scalars().first()

        if not user or user.password != request.password:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"msg": "用户名或密码错误"}
            )

        return {
            "msg": "验证通过，登录顺利完成",
            "userName": user.user_name,
            "phone": user.phone
        }

@app.get("/api/basicInfo/{phone}")
async def get_basic_info(phone: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.phone == phone))
    user = result.scalars().first()

    if not user:
        raise HTTPException(status_code=404, detail={"msg": "用户不存在"})

    return {
        "username": user.user_name,
        "phone": user.phone,
        "email": user.email,
        "avatarUrl": user.avatar_url,
        "onlineNumber": user.online_number
    }
from fastapi import HTTPException
from sqlalchemy import select

# 确保你的 UpdateUserInfoRequest 里的字段名和 User 表里的字段名能对应上
@app.post("/api/basicInfo/update/{phone}")
async def update_basic_info(phone: str, request: UpdateUserInfoRequest, db: AsyncSession = Depends(get_db)):
    # 1. 根据 phone 查询对应的 User 对象
    #    相当于 SQL: SELECT * FROM user_list WHERE phone = '...'
    result = await db.execute(select(User).where(User.phone == phone))
    user = result.scalars().first()

    # 2. 如果找不到人，报错
    if not user:
        raise HTTPException(status_code=404, detail={"msg": "用户不存在"})

    # 3. 修改数据
    #    直接把 request (前端传来的数据) 赋值给 user (数据库对象)
    #    注意：这里假设前端传来的 user_name 对应数据库的 user_name
    user.user_name = request.user_name
    user.email = request.email
    user.avatar_url = request.avatar_url

    # 4. 提交保存
    try:
        await db.commit()
        # 刷新对象，确保 user 变量里是数据库最新的数据（可选）
        await db.refresh(user) 
    except Exception as e:
        await db.rollback() # 如果出错（比如邮箱格式不对/数据库挂了），回滚
        raise HTTPException(status_code=500, detail={"msg": "更新失败", "error": str(e)})

    # 5. 返回成功信息
    return {
        "msg": "修改成功",
        "data": {
            "username": user.user_name,
            "phone": user.phone,
            "email": user.email,
            "avatarUrl": user.avatar_url
        }
    }

### --- 接口 1: 获取上传预签名 URL ---
@app.get("/api/oss/upload-params")
async def get_upload_params(
    file_name: str, 
    username: str, 
    case_name: str
):
    """
    根据 用户名/案件名/文件名 生成路径
    """
    # 构造规范的路径（处理掉可能导致路径解析错误的特殊字符）
    # 建议生产环境对 case_name 进行简单的字符清洗
    object_name = f"{username}/{case_name}/{file_name}"
    
    try:
        url = minio_client.presigned_put_object(
            BUCKET_NAME, 
            object_name, 
            expires=timedelta(minutes=10)
        )
        return {
            "uploadUrl": url, 
            "path": object_name
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# main.py
@app.get("/api/oss/preview")
async def get_preview_url(file_path: str):
    try:
        # 生成一个 1 小时内有效的预览链接
        url = minio_client.presigned_get_object(
            "court-cases", 
            file_path, 
            expires=timedelta(hours=1)
        )
        return {"url": url}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

from sqlalchemy.sql import func


class CaseModel(Base):
    __tablename__ = "cases"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_list.id", ondelete="CASCADE"))
    username = Column(String, index=True) # 冗余存储方便查询
    name = Column(String, nullable=False)
    case_no = Column(String)
    people = Column(Text)
    description = Column(Text)
    ocr_history = Column(JSON, default=[])
    
    # 级联关系：一个案件有多个文件，案件删除时文件记录自动删除
    owner = relationship("User", back_populates="cases")
    files = relationship("FileModel", back_populates="case", cascade="all, delete-orphan",lazy="selectin" )
class FileModel(Base):
    __tablename__ = "case_files"
    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, ForeignKey("cases.id", ondelete="CASCADE"))
    file_name = Column(String, nullable=False)
    file_path = Column(Text, nullable=False) # MinIO 路径
    file_size = Column(BigInteger)
    file_type = Column(String)

    case = relationship("CaseModel", back_populates="files")

class OcrUpdate(BaseModel):
    username: str  # 必须传入用户名进行校验
    ocr_history: list


from fastapi import FastAPI, Depends, HTTPException
from sqlalchemy.orm import Session,selectinload
from typing import List
from sqlalchemy.orm.attributes import flag_modified




# --- 1. 创建案件 (自动处理用户关联) ---
@app.post("/api/cases")
async def create_case(case_data: dict, db: Session = Depends(get_db)):
    username = case_data.get("username", "default_user")
    
    # 检查用户是否存在，不存在则创建
    result = await db.execute(select(User).where(User.phone == username))
    user = result.scalars().first()
    if not user:
        user = User(
            user_name='',
            phone=username,      # 暂时用 username 充当手机号
            password="default_password" # 必须提供一个默认密码
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    # 创建案件
    new_case = CaseModel(
        user_id=user.id,
        username=user.phone,
        name=case_data.get("name"),
        case_no=case_data.get("caseNo"),
        people=case_data.get("people"),
        description=case_data.get("desc"),
        ocr_history=[]
    )
    db.add(new_case)
    await db.commit()
    await db.refresh(new_case)
    return {"id": new_case.id, "status": "success"}

# --- 2. 获取当前用户的所有案件 (包含嵌套的文件列表) ---
@app.get("/api/cases")
async def get_my_cases(username: str, db: Session = Depends(get_db)):
   # 使用 select 代替 query
    stmt = (
        select(CaseModel)
        .options(selectinload(CaseModel.files)) # 关键：预加载关联的文件列表
        .where(CaseModel.username == username)
    )
    result = await db.execute(stmt)
    my_cases = result.scalars().all()
    
    # FastAPI 会自动将模型序列化为 JSON，包含 files 列表
    return my_cases

# --- 3. 当 MinIO 上传成功后，将文件信息存入数据库 ---
@app.post("/api/cases/{case_id}/files")
async def add_file_record(case_id: int, file_data: dict, db: Session = Depends(get_db)):
    # 确认案件是否存在
    result = await db.execute(select(CaseModel).where(CaseModel.id == case_id))
    target_case = result.scalars().first()
    if not target_case:
        raise HTTPException(status_code=404, detail="Case not found")

    new_file = FileModel(
        case_id=case_id,
        file_name=file_data.get("name"),
        file_path=file_data.get("path"),
        file_size=file_data.get("size"),
        file_type=file_data.get("type")
    )
    db.add(new_file)
    await db.commit()
    return {"status": "file_recorded"}

@app.post("/api/cases/{case_id}/files/delete")
async def delete_case_file(
    case_id: int,
    data: dict,  # 包含 username, file_path
    db: AsyncSession = Depends(get_db)
):
    username = data.get("username")
    file_path = data.get("file_path")

    # 1. 查询案件，并预加载关联的 files 对象列表
    # 使用 selectinload 确保 files 关系被正确加载到内存中
    stmt = select(CaseModel).where(
        CaseModel.id == case_id, 
        CaseModel.username == username
    ).options(selectinload(CaseModel.files))
    
    result = await db.execute(stmt)
    db_case = result.scalars().first()
    
    if not db_case:
        raise HTTPException(status_code=403, detail="无权操作此案件或案件不存在")

    # 2. 在关联的 FileModel 实例列表中定位要删除的对象
    target_file = None
    for f in db_case.files:
        # 假设 FileModel 中存储路径的字段名为 file_path
        if f.file_path == file_path:
            target_file = f
            break

    if not target_file:
        raise HTTPException(status_code=404, detail="数据库中未找到该文件记录")

    try:
        # 3. 执行删除逻辑
        # a. 从内存集合中移除，并从数据库中彻底删除该行记录
        db_case.files.remove(target_file)
        await db.delete(target_file)
        
        # b. 物理删除 MinIO 中的文件
        minio_client.remove_object("court-cases", file_path)
        
        # c. 提交事务（同步更新 case 和 file 表）
        await db.commit()
        return {"msg": "文件已从数据库和云端成功删除"}
        
    except Exception as e:
        await db.rollback()
        print(f"删除失败日志: {e}")
        raise HTTPException(status_code=500, detail=f"删除失败: {str(e)}")
    
@app.delete("/api/cases/{case_id}")
async def delete_case(
    case_id: int, 
    username: str, 
    db: AsyncSession = Depends(get_db)
):
    # 1. 查找案件并校验权限
    stmt = select(CaseModel).where(CaseModel.id == case_id, CaseModel.username == username)
    result = await db.execute(stmt)
    db_case = result.scalars().first()

    if not db_case:
        raise HTTPException(status_code=404, detail="案件不存在或无权操作")

    try:
        # 2. 清理 MinIO 中的物理文件
        # 假设你的文件路径存储在数据库中，或者都在名为 'case_{id}/' 的前缀下
        # 这里建议遍历 db_case.files 获取所有路径进行批量删除
        for file_obj in db_case.files:
            try:
                minio_client.remove_object("court-cases", file_obj.file_path)
            except Exception as e:
                print(f"MinIO 物理文件删除失败（可能已不存在）: {e}")

        # 3. 数据库删除
        # 如果你的模型定义了 cascade="all, delete-orphan"，
        # 删除 db_case 会自动删除关联的 FileModel 和 OCRRecordModel
        await db.delete(db_case)
        await db.commit()
        
        return {"msg": "案件及相关数据已全部清理"}

    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"删除失败: {str(e)}")

# --- 4. 更新 OCR 记录 ---
@app.put("/api/cases/{case_id}/ocr")
async def update_ocr(case_id: int, ocr_data: dict, db: Session = Depends(get_db)):
    target_case = db.query(CaseModel).filter(CaseModel.id == case_id).first()
    if target_case:
        # 在原有历史前插入新记录 (SQLAlchemy 修改 JSON 需要显式标记或替换)
        current_history = list(target_case.ocr_history)
        current_history.insert(0, ocr_data)
        target_case.ocr_history = current_history
        db.commit()
        return {"status": "ocr_updated"}
    raise HTTPException(status_code=404, detail="Case not found")

@app.post("/api/cases/{case_id}/ocr")
async def update_case_ocr(
    case_id: int, 
    data: OcrUpdate, 
    db: AsyncSession = Depends(get_db)
):
    # 1. 查询案件，同时验证所有权
    stmt = select(CaseModel).where(
        CaseModel.id == case_id,
        CaseModel.username == data.username
    )
    result = await db.execute(stmt)
    db_case = result.scalars().first()
    
    if not db_case:
        raise HTTPException(status_code=404, detail="案件未找到或无权访问")

    # 2. 更新数据
    # 直接赋值新数组（无论是 OCR 识别后新增，还是前端删除后变短的数组）
    db_case.ocr_history = data.ocr_history
    
    # 3. 核心修复：强制标记字段已修改
    # 这一步告诉 SQLAlchemy 即使列表对象引用看起来没变，内部数据也变了
    # 从而确保执行 SQL 的 UPDATE 语句
    flag_modified(db_case, "ocr_history")
    
    try:
        # 4. 提交事务
        await db.commit()
        
        # 可选：刷新对象以确保返回的是数据库中最新的状态
        # await db.refresh(db_case) 
        
        return {
            "msg": "OCR 记录已同步",
            "count": len(db_case.ocr_history)
        }
    except Exception as e:
        await db.rollback()
        # 打印真实错误以便调试
        print(f"Database Error: {e}")
        raise HTTPException(status_code=500, detail="保存失败")
    
if __name__ == "__main__":
    # 使用 8081 端口对接前端
    uvicorn.run(app, host="0.0.0.0", port=8082)