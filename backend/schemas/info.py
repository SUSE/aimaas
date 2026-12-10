import typing

from pydantic import BaseModel


class FilterModel(BaseModel):
    name: str
    description: str


class AuthInfoModel(BaseModel):
    password: bool
    oidc: bool
    oidc_name: str
    oidc_login_url: typing.Optional[str]


class InfoModel(BaseModel):
    version: str
    filters: typing.List[FilterModel]
    filters_per_type: typing.Dict[str, typing.List[str]]
    help: typing.Dict[str, typing.Optional[str]]
    auth: AuthInfoModel
