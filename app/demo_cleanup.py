"""Explicit, transactional cleanup for one temporary public-demo user.

This service is intended only for the isolated demo database. It deliberately
uses explicit bulk deletes because several legacy relationships do not cascade.
Uploaded files are removed only after the database transaction commits.
"""

from pathlib import Path

from sqlalchemy import false, or_

from app import db
from app.models import (
    AICredential, AIDraftSave, AIGenerationAttempt, AdminAuditLog, ApiToken,
    AppErrorLog, DemoSession, FeedbackMessage, FeedbackTicket, Project, StepRun,
    StepRunScreenshot, TestCase, TestCaseVersion, TestDataBatch, TestDataColumn,
    TestDataRow, TestDataSet, TestRun, TestRunDataSnapshot, TestStep,
    TestStepScreenshot, User,
)


def delete_demo_user(user_id, upload_dir):
    """Permanently remove a demo user and owned data; return deleted file count.

    Caller must enforce DEMO_MODE and invoke this only against the dedicated
    demo database. Any database failure rolls back all database changes and
    leaves files untouched.
    """
    user = db.session.get(User, user_id)
    if user is None:
        return 0

    project_ids = [value for (value,) in db.session.query(Project.id).filter_by(user_id=user_id).all()]
    case_query = db.session.query(TestCase.id)
    if project_ids:
        case_query = case_query.filter(TestCase.project_id.in_(project_ids))
    else:
        case_query = case_query.filter(false())
    case_ids = [value for (value,) in case_query.all()]

    run_filter = [TestRun.user_id == user_id]
    if case_ids:
        run_filter.append(TestRun.test_case_id.in_(case_ids))
    run_ids = [value for (value,) in db.session.query(TestRun.id).filter(or_(*run_filter)).all()]

    step_ids = []
    if case_ids:
        step_ids = [value for (value,) in db.session.query(TestStep.id).filter(TestStep.test_case_id.in_(case_ids)).all()]

    step_run_ids = []
    if run_ids:
        step_run_ids = [value for (value,) in db.session.query(StepRun.id).filter(StepRun.test_run_id.in_(run_ids)).all()]

    # Never destroy records owned by a different account. In an isolated
    # demo database these references should not exist; if they do, stop and
    # investigate rather than silently deleting another user's history.
    if case_ids:
        foreign_run = TestRun.query.filter(
            TestRun.test_case_id.in_(case_ids), TestRun.user_id != user_id
        ).first()
        if foreign_run:
            raise RuntimeError("Refusing demo cleanup: a foreign user's run references a demo test case")
        foreign_version = TestCaseVersion.query.filter(
            TestCaseVersion.test_case_id.in_(case_ids), TestCaseVersion.user_id != user_id
        ).first()
        if foreign_version:
            raise RuntimeError("Refusing demo cleanup: a foreign user's version references a demo test case")
        foreign_batch = TestDataBatch.query.filter(
            TestDataBatch.test_case_id.in_(case_ids), TestDataBatch.user_id != user_id
        ).first()
        if foreign_batch:
            raise RuntimeError("Refusing demo cleanup: a foreign user's batch references a demo test case")
        foreign_case_screenshot = TestStepScreenshot.query.filter(
            TestStepScreenshot.test_step_id.in_(step_ids) if step_ids else false(),
            TestStepScreenshot.user_id != user_id,
        ).first()
        if foreign_case_screenshot:
            raise RuntimeError("Refusing demo cleanup: a foreign user's screenshot references a demo test step")

    if step_run_ids:
        foreign_run_screenshot = StepRunScreenshot.query.filter(
            StepRunScreenshot.step_run_id.in_(step_run_ids),
            StepRunScreenshot.user_id != user_id,
        ).first()
        if foreign_run_screenshot:
            raise RuntimeError("Refusing demo cleanup: a foreign user's screenshot references a demo test run")

    if step_ids:
        foreign_step_run = db.session.query(StepRun.id).join(
            TestRun, StepRun.test_run_id == TestRun.id
        ).filter(
            StepRun.test_step_id.in_(step_ids), TestRun.user_id != user_id
        ).first()
        if foreign_step_run:
            raise RuntimeError("Refusing demo cleanup: a foreign user's run references a demo test step")

    screenshot_names = set()
    screenshot_names.update(
        value for (value,) in db.session.query(TestStepScreenshot.stored_name).filter(
            or_(TestStepScreenshot.user_id == user_id,
                TestStepScreenshot.test_step_id.in_(step_ids) if step_ids else false())
        ).all()
    )
    screenshot_names.update(
        value for (value,) in db.session.query(StepRunScreenshot.stored_name).filter(
            or_(StepRunScreenshot.user_id == user_id,
                StepRunScreenshot.step_run_id.in_(step_run_ids) if step_run_ids else false())
        ).all()
    )

    # Data batches must not cross ownership boundaries either.
    if case_ids:
        foreign_dataset_batch = db.session.query(TestDataBatch.id).join(
            TestDataSet, TestDataBatch.dataset_id == TestDataSet.id
        ).filter(
            TestDataSet.test_case_id.in_(case_ids), TestDataBatch.user_id != user_id
        ).first()
        if foreign_dataset_batch:
            raise RuntimeError("Refusing demo cleanup: a foreign user's batch references a demo data set")

    try:
        # Children of runs/steps must be removed before their parent rows.
        if run_ids:
            TestRunDataSnapshot.query.filter(TestRunDataSnapshot.test_run_id.in_(run_ids)).delete(synchronize_session=False)
        StepRunScreenshot.query.filter(
            or_(StepRunScreenshot.user_id == user_id,
                StepRunScreenshot.step_run_id.in_(step_run_ids) if step_run_ids else false())
        ).delete(synchronize_session=False)
        TestStepScreenshot.query.filter(
            or_(TestStepScreenshot.user_id == user_id,
                TestStepScreenshot.test_step_id.in_(step_ids) if step_ids else false())
        ).delete(synchronize_session=False)
        if step_run_ids:
            StepRun.query.filter(StepRun.id.in_(step_run_ids)).delete(synchronize_session=False)
        if run_ids:
            TestRun.query.filter(TestRun.id.in_(run_ids)).delete(synchronize_session=False)

        # Batches reference both test cases and data sets.
        batch_filter = [TestDataBatch.user_id == user_id]
        if case_ids:
            batch_filter.append(TestDataBatch.test_case_id.in_(case_ids))
        TestDataBatch.query.filter(or_(*batch_filter)).delete(synchronize_session=False)

        if step_ids:
            TestStep.query.filter(TestStep.id.in_(step_ids)).delete(synchronize_session=False)
        version_filter = [TestCaseVersion.user_id == user_id]
        if case_ids:
            version_filter.append(TestCaseVersion.test_case_id.in_(case_ids))
        TestCaseVersion.query.filter(or_(*version_filter)).delete(synchronize_session=False)

        dataset_ids = []
        if case_ids:
            dataset_ids = [value for (value,) in db.session.query(TestDataSet.id).filter(TestDataSet.test_case_id.in_(case_ids)).all()]
        if dataset_ids:
            # Preserve historical snapshots belonging to other users. Clear
            # only their optional data-set/row references before deleting the
            # demo-owned data set; the immutable snapshot payload stays intact.
            TestRunDataSnapshot.query.filter(
                TestRunDataSnapshot.dataset_id.in_(dataset_ids)
            ).update({
                TestRunDataSnapshot.dataset_id: None,
                TestRunDataSnapshot.data_row_id: None,
            }, synchronize_session=False)
            TestDataRow.query.filter(TestDataRow.dataset_id.in_(dataset_ids)).delete(synchronize_session=False)
            TestDataColumn.query.filter(TestDataColumn.dataset_id.in_(dataset_ids)).delete(synchronize_session=False)
            TestDataSet.query.filter(TestDataSet.id.in_(dataset_ids)).delete(synchronize_session=False)
        if case_ids:
            TestCase.query.filter(TestCase.id.in_(case_ids)).delete(synchronize_session=False)
        if project_ids:
            Project.query.filter(Project.id.in_(project_ids)).delete(synchronize_session=False)

        # Server-side demo-session records are deleted before the user.
        DemoSession.query.filter_by(user_id=user_id).delete(synchronize_session=False)

        # Remaining records with direct user references.
        ApiToken.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        ticket_ids = [value for (value,) in db.session.query(FeedbackTicket.id).filter_by(user_id=user_id).all()]
        message_filter = [FeedbackMessage.sender_id == user_id]
        if ticket_ids:
            message_filter.append(FeedbackMessage.ticket_id.in_(ticket_ids))
        FeedbackMessage.query.filter(or_(*message_filter)).delete(synchronize_session=False)
        if ticket_ids:
            FeedbackTicket.query.filter(FeedbackTicket.id.in_(ticket_ids)).delete(synchronize_session=False)
        AdminAuditLog.query.filter(or_(
            AdminAuditLog.actor_user_id == user_id,
            AdminAuditLog.target_user_id == user_id,
        )).delete(synchronize_session=False)
        AppErrorLog.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        AIGenerationAttempt.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        AIDraftSave.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        AICredential.query.filter_by(user_id=user_id).delete(synchronize_session=False)

        db.session.delete(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    directory = Path(upload_dir).resolve()
    deleted_files = 0
    for stored_name in screenshot_names:
        if not stored_name or Path(stored_name).name != stored_name:
            continue
        candidate = (directory / stored_name).resolve()
        if candidate.parent != directory:
            continue
        try:
            candidate.unlink(missing_ok=True)
            deleted_files += 1
        except OSError:
            # Database cleanup is already committed; caller can log and retry
            # orphan-file cleanup without resurrecting the deleted account.
            continue
    return deleted_files
