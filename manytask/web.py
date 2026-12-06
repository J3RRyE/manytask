import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote

import flask.sessions
import gitlab
from authlib.integrations.base_client import OAuthError
from authlib.integrations.flask_client import OAuth
from flask import Blueprint, Response, abort, current_app, redirect, render_template, request, session, url_for
from flask.typing import ResponseReturnValue

from . import glab
from .course import Course, get_current_time
from .config import TaskReviewStatus


SESSION_VERSION = 1.5


logger = logging.getLogger(__name__)
bp = Blueprint("web", __name__)


def valid_session(user_session: flask.sessions.SessionMixin) -> bool:
    return (
        "gitlab" in user_session
        and "version" in user_session["gitlab"]
        and user_session["gitlab"]["version"] >= SESSION_VERSION
        and "username" in user_session["gitlab"]
        and "user_id" in user_session["gitlab"]
        and "repo" in user_session["gitlab"]
        and "course_admin" in user_session["gitlab"]
    )


def format_review_status(status: TaskReviewStatus) -> bool | None:
    if status == TaskReviewStatus.ACCEPTED:
        return True
    if status == TaskReviewStatus.REJECTED:
        return False
    return None


@dataclass(frozen=True)
class PageScores:
    available: bool = False
    scores: dict[str, int] = field(default_factory=dict)
    reviews: dict[str, bool | None] = field(default_factory=dict)
    stats: dict[str, float] = field(default_factory=dict)
    bonus: int = 0
    cache_age: timedelta | None = None


def load_page_scores(course: Course, username: str) -> PageScores:
    if course.googledoc_api is None:
        return PageScores()
    rating_table = course.rating_table
    try:
        cache_time = datetime.fromisoformat(str(rating_table.get_scores_update_timestamp()))
        cache_delta = datetime.now(tz=cache_time.tzinfo) - cache_time
    except ValueError:
        cache_delta = timedelta(days=365)
    if course.debug or cache_delta.total_seconds() > 3600:
        rating_table.update_cached_scores()
        cache_time = datetime.fromisoformat(str(rating_table.get_scores_update_timestamp()))
        cache_delta = datetime.now(tz=cache_time.tzinfo) - cache_time
    return PageScores(
        available=True,
        scores=rating_table.get_scores(username),
        reviews={name: format_review_status(item.status) for name, item in rating_table.get_reviews(username).items()},
        stats=rating_table.get_stats(),
        bonus=rating_table.get_bonus_score(username),
        cache_age=cache_delta,
    )


@bp.route("/")
def course_page() -> ResponseReturnValue:
    course: Course = current_app.course  # type: ignore

    if not course.config:
        return redirect(url_for("web.not_ready"))

    if current_app.debug:
        student_username = "guest"
        student_repo = course.gitlab_api.get_url_for_repo(student_username)
        student_course_admin = True  # request.args.get('admin', None) is not None
    else:
        if not valid_session(session):
            return redirect(url_for("web.signup"))
        student_username = session["gitlab"]["username"]
        student_repo = session["gitlab"]["repo"]
        student_course_admin = session["gitlab"]["course_admin"]

    from .antiplag.web.auth import current_admin

    antiplag_admin = current_admin()
    if current_app.config.get("MANYTASK_READ_ONLY"):
        student_course_admin = antiplag_admin is not None
    grades = load_page_scores(course, student_username)

    return render_template(
        "tasks.html",
        task_base_url=course.gitlab_api.get_url_for_task_base(),
        username=student_username,
        course_name=course.name,
        current_course=course,
        gitlab_url=course.gitlab_api.base_url,
        gdoc_url=course.googledoc_api.get_spreadsheet_url() if course.googledoc_api else None,
        show_allscores=course.show_allscores and grades.available,
        scores_available=grades.available,
        student_repo_url=student_repo,
        student_ci_url=f"{student_repo}/pipelines" if student_repo else None,
        manytask_version=course.manytask_version,
        links=course.config.ui.links or dict(),
        scores=grades.scores,
        reviews=grades.reviews,
        merge_requests={},
        approved_score=sum(score for task, score in grades.scores.items() if grades.reviews.get(task)),
        bonus_score=grades.bonus,
        now=get_current_time(),
        task_stats=grades.stats,
        course_favicon=course.favicon,
        is_course_admin=student_course_admin,
        show_antiplag=antiplag_admin is not None,
        cache_time=grades.cache_age,
    )


@bp.get("/solutions")
def get_solutions() -> ResponseReturnValue:
    course: Course = current_app.course  # type: ignore

    if not course.config:
        return redirect(url_for("web.not_ready"))
    if current_app.config.get("MANYTASK_READ_ONLY"):
        from .antiplag.web.auth import current_admin

        abort(404 if current_admin() else 403)

    if current_app.debug:
        student_course_admin = True  # request.args.get('admin', None) is not None
    else:
        if not valid_session(session):
            return redirect(url_for("web.signup"))
        student_course_admin = session["gitlab"]["course_admin"]

    if not student_course_admin:
        return "Possible only for admins", 403

    # ----- get and validate request parameters ----- #
    if "task" not in request.args:
        return "You didn't provide required param `task`", 400
    task_name = request.args["task"]

    # TODO: parameter to return not aggregated solutions

    # ----- logic ----- #
    try:
        _, _ = course.deadlines.find_task(task_name)
    except KeyError:
        return f"There is no task with name `{task_name}` (or it is disabled)", 404

    zip_bytes_io = course.solutions_api.get_task_aggregated_zip_io(task_name)
    if not zip_bytes_io:
        return f"Unable to get zip for {task_name}", 500

    _now_str = datetime.utcnow().strftime("%Y-%m-%d-%H-%M-%S")
    filename = f"aggregated-solutions-{task_name}-{_now_str}.zip"

    return Response(
        zip_bytes_io.getvalue(),
        mimetype="application/zip",
        headers={"Content-Disposition": f"attachment;filename={filename}"},
    )


@bp.route("/signup", methods=["GET", "POST"])
def signup() -> ResponseReturnValue:
    course: Course = current_app.course  # type: ignore

    if not course.config and not current_app.debug:
        return redirect(url_for("web.not_ready"))

    # ---- render page ---- #
    if request.method == "GET":
        return render_template(
            "signup.html",
            course_name=course.name,
            course_favicon=course.favicon,
            manytask_version=course.manytask_version,
            base_url=course.gitlab_api.base_url,
            read_only=current_app.config.get("MANYTASK_READ_ONLY", False),
        )

    # ----  register a new user ---- #
    # render template with error... if error
    user = glab.User(
        username=request.form["username"].strip(),
        firstname=request.form["firstname"].strip(),
        surname=request.form["surname"].strip(),
        patronymic=request.form.get("patronymic", "").strip(),
        email=request.form["email"].strip(),
        password=request.form["password"],
    )

    try:
        if not secrets.compare_digest(request.form["secret"], course.registration_secret) and \
            not secrets.compare_digest(request.form["secret"], course.admin_registration_secret):
            raise Exception("Invalid registration secret")
        if not secrets.compare_digest(request.form["password"], request.form["password2"]):
            raise Exception("Passwords don't match")
        _ = glab.map_gitlab_user_to_student(course.gitlab_api.register_new_user(user))   
    except Exception as e:
        logger.warning(f"User registration failed: {e}")
        return render_template(
            "signup.html",
            error_message=str(e),
            course_name=course.name,
            course_favicon=course.favicon,
            base_url=course.gitlab_api.base_url,
        )
    return redirect(url_for("web.login"))


@bp.route("/login", methods=["GET"])
def login() -> ResponseReturnValue:
    """Only way to login - gitlab oauth"""
    course: Course = current_app.course  # type: ignore
    oauth: OAuth = current_app.oauth  # type: ignore

    if not course.config:
        return redirect(url_for("web.not_ready"))

    redirect_uri = url_for("web.login_finish", _external=True)

    return oauth.gitlab.authorize_redirect(redirect_uri)


@bp.route("/login_finish")
def login_finish() -> ResponseReturnValue:
    """Callback for gitlab oauth"""
    course: Course = current_app.course  # type: ignore
    oauth: OAuth = current_app.oauth  # type: ignore

    if not course.config:
        return redirect(url_for("web.not_ready"))

    # ----- oauth authorize ----- #
    try:
        gitlab_oauth_token = oauth.gitlab.authorize_access_token()
    except OAuthError:
        return redirect(url_for("web.login"))

    gitlab_access_token: str = gitlab_oauth_token["access_token"]
    # gitlab_openid_user = oauth.gitlab.parse_id_token(
    #     gitlab_oauth_token,
    #     nonce='', claims_options={'iss': {'essential': False}}
    # )

    # get oauth student
    # TODO do not return 502 (raise_for_status below)
    student = course.gitlab_api.get_authenticated_student(gitlab_access_token)

    read_only = current_app.config.get("MANYTASK_READ_ONLY")
    group = current_app.config.get("MANYTASK_STUDENTS_URL")
    repo = f"{group.rstrip('/')}/{quote(student.username, safe='')}" if group else None
    identity = {
        "username": student.username,
        "user_id": student.id,
        "course_admin": student.course_admin,
        "repo": repo if read_only else student.repo,
        "version": SESSION_VERSION,
    }
    if not read_only:
        identity.update(oauth_access_token=gitlab_access_token, oauth_refresh_token=gitlab_oauth_token["refresh_token"])
    session["gitlab"] = identity
    session.permanent = True
    if not read_only and course.gitlab_api.get_project(student) is None:
        return redirect(url_for("web.create_project"))
    return redirect(url_for("web.course_page"))

@bp.route("/create_project", methods=["GET", "POST"])
def create_project() -> ResponseReturnValue:
    course: Course = current_app.course  # type: ignore

    if not course.config and not current_app.debug:
        return redirect(url_for("web.not_ready"))
    
    if not valid_session(session):
        return redirect(url_for("web.signup"))

    # ---- render page ---- #
    if request.method == "GET":
        return render_template(
            "create_project.html",
            course_name=course.name,
            course_favicon=course.favicon,
            manytask_version=course.manytask_version,
        )

    if not secrets.compare_digest(request.form["secret"], course.registration_secret) and \
        not secrets.compare_digest(request.form["secret"], course.admin_registration_secret):
        logger.warning("Wrong registration secret when creating project")
        return render_template(
            "create_project.html",
            error_message="Wrong registration secret.",
            course_name=course.name,
            course_favicon=course.favicon,
            base_url=course.gitlab_api.base_url,
        )

    gitlab_access_token: str = session["gitlab"]["oauth_access_token"]
    student = course.gitlab_api.get_authenticated_student(gitlab_access_token)
    admin_secret = course.admin_registration_secret
    if (
        admin_secret and admin_secret != course.registration_secret and admin_secret != "admin_registration_secret"
        and secrets.compare_digest(request.form["secret"], admin_secret)
    ):
        course.gitlab_api.make_reviewer(student)

    # Create use if needed
    try:
        course.gitlab_api.create_project(student)
    except gitlab.GitlabError as ex:
        logger.error(f"Project creation failed: {ex.error_message}")
        return render_template("signup.html", error_message=ex.error_message, course_name=course.name)

    return redirect(url_for("web.course_page"))


@bp.route("/logout")
def logout() -> ResponseReturnValue:
    session.pop("gitlab", None)
    return redirect(url_for("web.course_page"))


@bp.route("/not_ready")
def not_ready() -> ResponseReturnValue:
    course: Course = current_app.course  # type: ignore

    if course.config and not current_app.debug:
        return redirect(url_for("web.course_page"))

    return render_template(
        "not_ready.html",
        manytask_version=course.manytask_version,
    )
