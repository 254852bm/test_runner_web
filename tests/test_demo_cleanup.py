import pytest
from pathlib import Path
from datetime import datetime, timedelta

from app import create_app, db
from app.demo_cleanup import delete_demo_user
from app.models import (
    AIDraftSave, AIGenerationAttempt, ApiToken, AppErrorLog, DemoSession, FeedbackMessage,
    FeedbackTicket, Project, StepRun, StepRunScreenshot, TestCase,
    TestCaseVersion, TestDataBatch, TestDataColumn, TestDataRow, TestDataSet,
    TestRun, TestRunDataSnapshot, TestStep, TestStepScreenshot, User,
)


@pytest.fixture()
def app(tmp_path):
    instance_path = tmp_path / "instance"
    instance_path.mkdir()
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-only-secret",
        "INSTANCE_PATH": str(instance_path),
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'demo-cleanup.sqlite'}",
        "DEMO_DATABASE_URL": f"sqlite:///{tmp_path / 'demo-cleanup.sqlite'}",
        "PRODUCTION_DATABASE_PATH": str(tmp_path.parent.parent / "production-storage" / "production.sqlite"),
        "DEMO_MODE": True,
    })
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def test_cleanup_removes_demo_user_graph_and_uploaded_files(app, tmp_path):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    (upload_dir / "case.png").write_bytes(b"case")
    (upload_dir / "run.png").write_bytes(b"run")

    with app.app_context():
        user = User(email="temporary@example.test", password="hashed")
        db.session.add(user)
        db.session.flush()
        project = Project(name="Temporary project", user_id=user.id)
        db.session.add(project)
        db.session.flush()
        case = TestCase(title="Case", precondition="", steps="Step", project_id=project.id)
        db.session.add(case)
        db.session.flush()
        version = TestCaseVersion(
            test_case_id=case.id, version_number=1, title="Case",
            precondition="", steps="Step", user_id=user.id,
        )
        step = TestStep(test_case_id=case.id, position=0, action="Click")
        dataset = TestDataSet(test_case_id=case.id, name="Data")
        db.session.add_all([version, step, dataset])
        db.session.flush()
        column = TestDataColumn(dataset_id=dataset.id, key="login", label="Login")
        row = TestDataRow(dataset_id=dataset.id, name="Row", values_json={"login": "demo"})
        run = TestRun(status="PASS", test_case_id=case.id, version_id=version.id, user_id=user.id)
        db.session.add_all([column, row, run])
        db.session.flush()
        step_run = StepRun(test_run_id=run.id, test_step_id=step.id, status="PASS", step_text="Click")
        db.session.add(step_run)
        db.session.flush()
        db.session.add_all([
            TestStepScreenshot(test_step_id=step.id, user_id=user.id, stored_name="case.png", original_name="case.png", mime_type="image/png", size_bytes=4),
            StepRunScreenshot(step_run_id=step_run.id, user_id=user.id, stored_name="run.png", original_name="run.png", mime_type="image/png", size_bytes=3),
            TestRunDataSnapshot(test_run_id=run.id, dataset_id=dataset.id, data_row_id=row.id, dataset_name_snapshot="Data", row_name_snapshot="Row", values_snapshot_json={}),
            TestDataBatch(token="batch-token", user_id=user.id, test_case_id=case.id, dataset_id=dataset.id, row_ids_json=[]),
            ApiToken(user_id=user.id, token="a" * 64),
            FeedbackTicket(user_id=user.id, subject="Temporary"),
            AIGenerationAttempt(user_id=user.id),
            AIDraftSave(token="draft-token", user_id=user.id, project_id=project.id),
            DemoSession(user_id=user.id, token_hash="d" * 64, expires_at=datetime.utcnow() + timedelta(minutes=10)),
            AppErrorLog(endpoint="demo", method="GET", error_type="TestError", user_id=user.id),
        ])
        db.session.flush()
        ticket = FeedbackTicket.query.filter_by(user_id=user.id).one()
        db.session.add(FeedbackMessage(ticket_id=ticket.id, sender_id=user.id, message="Temporary"))
        user_id = user.id
        db.session.commit()

        deleted_files = delete_demo_user(user_id, upload_dir)
        assert deleted_files == 2
        assert db.session.get(User, user_id) is None
        for model in [Project, TestCase, TestCaseVersion, TestStep, TestStepScreenshot,
                      TestRun, StepRun, StepRunScreenshot, TestRunDataSnapshot,
                      TestDataSet, TestDataColumn, TestDataRow, TestDataBatch,
                      ApiToken, FeedbackTicket, FeedbackMessage, AIGenerationAttempt,
                      AIDraftSave, AppErrorLog, DemoSession]:
            assert model.query.count() == 0, model.__name__
        assert not (upload_dir / "case.png").exists()
        assert not (upload_dir / "run.png").exists()


def test_cleanup_missing_user_is_safe(app, tmp_path):
    with app.app_context():
        assert delete_demo_user(999999, tmp_path) == 0


def test_cleanup_does_not_touch_another_users_workspace(app, tmp_path):
    with app.app_context():
        temporary = User(email="temporary-owner@example.test", password="hashed")
        permanent = User(email="another-owner@example.test", password="hashed")
        db.session.add_all([temporary, permanent])
        db.session.flush()
        temporary_project = Project(name="Temporary", user_id=temporary.id)
        permanent_project = Project(name="Keep me", user_id=permanent.id)
        db.session.add_all([temporary_project, permanent_project])
        db.session.flush()
        permanent_case = TestCase(
            title="Other user's case", precondition="", steps="Keep",
            project_id=permanent_project.id,
        )
        db.session.add(permanent_case)
        temporary_id = temporary.id
        permanent_id = permanent.id
        permanent_project_id = permanent_project.id
        db.session.commit()

        delete_demo_user(temporary_id, tmp_path)

        assert db.session.get(User, temporary_id) is None
        assert db.session.get(User, permanent_id) is not None
        assert db.session.get(Project, permanent_project_id) is not None
        assert TestCase.query.filter_by(project_id=permanent_project_id).count() == 1
