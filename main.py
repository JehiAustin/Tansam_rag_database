import os
import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import create_engine, text, event

# Max file size: 10MB
MAX_FILE_SIZE = 10 * 1024 * 1024


SQL_ECHO = os.getenv("SQL_ECHO", "0") == "1"
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "10"))
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "20"))
DB_POOL_TIMEOUT = int(os.getenv("DB_POOL_TIMEOUT", "30"))

logging.basicConfig(level=logging.INFO)
if SQL_ECHO:
    logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO)

engine = create_engine(
    "sqlite:///./app.db",
    connect_args={"check_same_thread": False},
    pool_size=DB_POOL_SIZE,
    max_overflow=DB_MAX_OVERFLOW,
    pool_timeout=DB_POOL_TIMEOUT,
    pool_pre_ping=True,
    echo=False,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.execute("PRAGMA busy_timeout=5000;")
    cursor.close()


def init_db():
    """Create the items and files tables if they don't exist."""
    with engine.begin() as conn:
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            price REAL DEFAULT 0
        )
    """))
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            content_type TEXT,
            content BLOB NOT NULL
        )
    """))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database on startup."""
    init_db()
    yield
    # cleanup if needed


app = FastAPI(
    title="Simple Database API",
    description="FastAPI + SQLite API running on localhost",
    lifespan=lifespan,
)


# Pydantic models
class ItemCreate(BaseModel):
    name: str
    description: Optional[str] = None
    price: float = 0


class ItemUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None


class ItemResponse(BaseModel):
    id: int
    name: str
    description: Optional[str]
    price: float


# API Endpoints - Root & Items
@app.get("/")
def root():
    """Health check - API is running."""
    return {"message": "Simple Database API is running on localhost", "status": "ok"}


@app.get("/items", response_model=list[ItemResponse])
def get_all_items():
    """Get all items from the database."""
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, name, description, price FROM items")).mappings().all()
    return [{"id": r["id"], "name": r["name"], "description": r["description"], "price": r["price"]} for r in rows]


@app.get("/items/{item_id}", response_model=ItemResponse)
def get_item(item_id: int):
    """Get a single item by ID."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, name, description, price FROM items WHERE id = :id"),
            {"id": item_id},
        ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"id": row["id"], "name": row["name"], "description": row["description"], "price": row["price"]}


@app.post("/items", response_model=ItemResponse)
def create_item(item: ItemCreate):
    """Create a new item."""
    with engine.begin() as conn:
        result = conn.execute(
            text("INSERT INTO items (name, description, price) VALUES (:name, :description, :price)"),
            {"name": item.name, "description": item.description, "price": item.price},
        )
        item_id = result.lastrowid
    return {"id": item_id, "name": item.name, "description": item.description, "price": item.price}


@app.put("/items/{item_id}", response_model=ItemResponse)
def update_item(item_id: int, item: ItemUpdate):
    """Update an existing item."""
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT id, name, description, price FROM items WHERE id = :id"),
            {"id": item_id},
        ).mappings().first()
        if row is None:
            raise HTTPException(status_code=404, detail="Item not found")

        name = item.name if item.name is not None else row["name"]
        description = item.description if item.description is not None else row["description"]
        price = item.price if item.price is not None else row["price"]

        conn.execute(
            text("UPDATE items SET name = :name, description = :description, price = :price WHERE id = :id"),
            {"name": name, "description": description, "price": price, "id": item_id},
        )
    return {"id": item_id, "name": name, "description": description, "price": price}


@app.delete("/items/{item_id}")
def delete_item(item_id: int):
    """Delete an item."""
    with engine.begin() as conn:
        result = conn.execute(text("DELETE FROM items WHERE id = :id"), {"id": item_id})
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Item not found")
    return {"message": "Item deleted successfully"}


# ============ File upload endpoints ============

@app.post("/files")
async def upload_file(file: UploadFile = File(...)):
    """Upload a file and store it in the database."""
    try:
        if not file.filename:
            raise HTTPException(status_code=400, detail="Filename is required")
        
        content = await file.read()
        file_size = len(content)
        
        if file_size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413, 
                detail=f"File too large. Max size: {MAX_FILE_SIZE // (1024*1024)}MB, your file: {file_size / (1024*1024):.2f}MB"
            )

        with engine.begin() as conn:
            result = conn.execute(
                text("INSERT INTO files (filename, content_type, content) VALUES (:filename, :content_type, :content)"),
                {
                    "filename": file.filename,
                    "content_type": file.content_type or "application/octet-stream",
                    "content": content,
                },
            )
            file_id = result.lastrowid
        return {
            "id": file_id,
            "filename": file.filename,
            "size_bytes": file_size,
            "content_type": file.content_type,
            "message": "File saved to database",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error uploading file: {str(e)}")


@app.get("/files")
def list_files():
    """List all files stored in the database."""
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, filename, content_type FROM files")).mappings().all()
    return [{"id": r["id"], "filename": r["filename"], "content_type": r["content_type"]} for r in rows]


@app.delete("/files")
def delete_all_files():
    """Delete all files from the database."""
    with engine.begin() as conn:
        result = conn.execute(text("DELETE FROM files"))
        deleted_count = result.rowcount
    return {"message": f"Deleted {deleted_count} file(s) successfully"}


@app.get("/files/{file_id}")
def download_file(file_id: int):
    """Download a file from the database by ID."""
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT filename, content_type, content FROM files WHERE id = :id"),
            {"id": file_id},
        ).mappings().first()

    if row is None:
        raise HTTPException(status_code=404, detail="File not found")

    return Response(
        content=bytes(row["content"]),
        media_type=row["content_type"] or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{row["filename"]}"'},
    )


@app.delete("/files/{file_id}")
def delete_file(file_id: int):
    """Delete a file from the database."""
    with engine.begin() as conn:
        result = conn.execute(text("DELETE FROM files WHERE id = :id"), {"id": file_id})
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="File not found")
    return {"message": "File deleted successfully"}
