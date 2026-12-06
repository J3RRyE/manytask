"""Управление списком аккаунтов MOSS."""

from flask import flash, redirect, request, url_for
from flask.typing import ResponseReturnValue

from ..settings import parse_moss_accounts
from . import bp, store


@bp.post("/moss/accounts")
def save_moss_accounts() -> ResponseReturnValue:
    if request.form.get("action") == "clear":
        store().save_moss_accounts(())
        flash("Список аккаунтов MOSS очищен.", "success")
    else:
        try:
            accounts = parse_moss_accounts(request.form.get("accounts", ""))
            if not accounts:
                raise ValueError("Введите хотя бы один ID аккаунта MOSS.")
            store().save_moss_accounts(accounts)
            flash("Список аккаунтов MOSS сохранён.", "success")
        except ValueError as error:
            flash(str(error), "danger")
    return redirect(url_for("antiplag.section", name="moss"))
