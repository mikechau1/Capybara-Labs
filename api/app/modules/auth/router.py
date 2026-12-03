from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from app.db import DbSession
from app.modules.auth.dependencies import CurrentUser
from app.modules.auth.dev_users import DEV_USERS
from app.modules.sources.models import Department
from app.shared.types import Principal, Role

router = APIRouter(tags=["auth"])


@router.get("/me", response_model=Principal)
def me(user: CurrentUser) -> Principal:
    return user


class Person(BaseModel):
    user_id: str
    display_name: str
    department: str
    role: Role


class DepartmentEntry(BaseModel):
    id: str
    name: str


class Directory(BaseModel):
    people: list[Person]
    departments: list[DepartmentEntry]


@router.get("/directory", response_model=Directory)
def directory(user: CurrentUser, db: DbSession) -> Directory:
    """Who and which departments a grant can name, for the Policies page's lists.

    The people are the demo company's: the Keycloak realm's users, the same as dev mode's
    (auth/dev_users.py, kept in step with the realm by tests/test_dev_users.py). The API keeps
    no user store, so a deployment with its own identity provider would list them from there.
    Departments come from the database, with their names only (never a webhook)."""
    people = sorted(DEV_USERS.values(), key=lambda p: p.display_name)
    rows = db.scalars(select(Department).order_by(Department.id)).all()
    return Directory(
        people=[
            Person(
                user_id=p.user_id, display_name=p.display_name, department=p.department, role=p.role
            )
            for p in people
        ],
        departments=[DepartmentEntry(id=d.id, name=d.name) for d in rows],
    )
