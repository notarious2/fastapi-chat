from fastapi import File, Form, UploadFile
from pydantic import EmailStr

USERNAME_PATTERN = r"^[A-Za-z0-9_.-]+$"


class UserRegisterSchema:
    def __init__(
        self,
        email: EmailStr = Form(...),
        # no "@": an identifier with "@" is looked up as an email at login
        username: str = Form(min_length=2, max_length=150, pattern=USERNAME_PATTERN),
        password: str = Form(min_length=6, max_length=128),
        first_name: str = Form(max_length=150),
        last_name: str = Form(max_length=150),
        # validated by content (JPEG, PNG or WebP, at most 5 MB) in the endpoint
        uploaded_image: UploadFile | None = File(None),
    ):
        self.email = email
        self.username = username
        self.password = password
        self.first_name = first_name
        self.last_name = last_name
        self.uploaded_image = uploaded_image
