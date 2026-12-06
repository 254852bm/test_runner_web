from flask import Blueprint, render_template, redirect, url_for, request, flash, send_file, abort, current_app, jsonify
from flask_login import login_required, current_user
from flask_wtf.csrf import validate_csrf, ValidationError
import re
from markdown import markdown
from markdown.extensions.toc import slugify_unicode
from app import db
from app.models import Project, TestCase, TestCaseVersion, TestRun, TestStep, TestStepScreenshot, StepRun, StepRunScreenshot, ApiToken, FeedbackTicket, FeedbackMessage, User, TestDataSet, TestDataColumn, TestDataRow, TestRunDataSnapshot, TestDataBatch
from app.test_data import prepare_test_data, redact_secrets
from app.test_data_crypto import encrypt_secret_values, decrypt_secret_values
from datetime import datetime
import secrets
import os
from pathlib import Path
from werkzeug.utils import secure_filename
from sqlalchemy.exc import OperationalError

main_bp = Blueprint('main', __name__)


STATUS_LABELS = {
    'PASS': 'Пройден',
    'FAIL': 'Не пройден',
    'SKIP': 'Пропущен',
}


def user_project(project_id):
    project = Project.query.get_or_404(project_id)
    if project.user_id != current_user.id:
        flash('Доступ запрещён', 'danger')
        return None
    return project


def ensure_test_steps(test):
    """Создаёт структурированные шаги для старых тест-кейсов."""
    steps = TestStep.query.filter_by(test_case_id=test.id).order_by(TestStep.position).all()
    if steps:
        return steps

    step_lines = [line.strip() for line in (test.steps or '').splitlines() if line.strip()]
    expected_lines = [line.strip() for line in (test.expected_result or '').splitlines() if line.strip()]

    if not step_lines:
        return []

    for position, action in enumerate(step_lines, start=1):
        expected = expected_lines[position - 1] if position <= len(expected_lines) else ''
        db.session.add(TestStep(
            test_case_id=test.id,
            position=position,
            action=action,
            expected_result=expected
        ))
    db.session.commit()
    return TestStep.query.filter_by(test_case_id=test.id).order_by(TestStep.position).all()


def save_test_steps(test, actions, expected_results, source_step_ids=None):
    """
    Rebuild current steps while keeping historical StepRun snapshots intact.
    source_step_ids identifies the existing step represented by each submitted
    row; blank IDs represent newly added steps. This prevents reordering or
    deleting a step from silently changing which current step a historical FK
    points to. If its original step was removed, use the first remaining step
    only to satisfy the non-null FK; history display must use StepRun snapshots.
    """
    normalized_pairs = [
        (action.strip(), expected.strip())
        for action, expected in zip(actions, expected_results)
        if action and action.strip()
    ]
    if not normalized_pairs:
        raise ValueError('Тест-кейс должен содержать хотя бы один шаг.')

    old_steps = TestStep.query.filter_by(test_case_id=test.id).order_by(TestStep.position).all()
    old_by_id = {step.id: step for step in old_steps}
    source_step_ids = list(source_step_ids or [])
    new_steps = []
    source_to_new = {}
    for position, (action, expected) in enumerate(normalized_pairs, start=1):
        step = TestStep(
            test_case_id=test.id,
            position=position,
            action=action,
            expected_result=expected
        )
        db.session.add(step)
        new_steps.append(step)
        source_id = source_step_ids[position - 1] if position - 1 < len(source_step_ids) else None
        if source_id in old_by_id and source_id not in source_to_new:
            source_to_new[source_id] = step

    db.session.flush()
    fallback_step_id = new_steps[0].id if new_steps else None
    for old_step in old_steps:
        replacement = source_to_new.get(old_step.id)
        replacement_id = replacement.id if replacement is not None else fallback_step_id
        if replacement_id is not None:
            StepRun.query.filter_by(test_step_id=old_step.id).update(
                {StepRun.test_step_id: replacement_id},
                synchronize_session=False
            )
        for screenshot in old_step.screenshots:
            db.session.delete(screenshot)
        db.session.delete(old_step)


def save_uploaded_screenshots(uploads, user_id, step_run_id=None, test_step_id=None):
    """Проверяет изображения до записи и сохраняет их вне репозитория."""
    uploads = [item for item in uploads if item and item.filename]
    if len(uploads) > 5:
        raise ValueError('Для одного шага можно прикрепить не более 5 изображений.')

    prepared = []
    for upload in uploads:
        data = upload.read(2 * 1024 * 1024 + 1)
        if not data:
            continue
        if len(data) > 2 * 1024 * 1024:
            raise ValueError('Размер одного изображения не должен превышать 2 МБ.')
        if data[:3] == bytes([255, 216, 255]):
            image_type = 'jpeg'
        elif data.startswith(bytes([137, 80, 78, 71, 13, 10, 26, 10])):
            image_type = 'png'
        elif data.startswith((b'GIF87a', b'GIF89a')):
            image_type = 'gif'
        elif len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            image_type = 'webp'
        else:
            raise ValueError('Разрешены только изображения PNG, JPEG, GIF и WEBP.')
        mime_types = {'jpeg': 'image/jpeg', 'png': 'image/png', 'gif': 'image/gif', 'webp': 'image/webp'}
        extension = 'jpg' if image_type == 'jpeg' else image_type
        original_name = secure_filename(upload.filename or '')[:255] or f'screenshot.{extension}'
        prepared.append((data, extension, original_name, mime_types[image_type]))

    upload_dir = Path(current_app.instance_path) / 'step-screenshots'
    upload_dir.mkdir(parents=True, exist_ok=True)
    saved_paths = []
    try:
        for data, extension, original_name, mime_type in prepared:
            stored_name = secrets.token_hex(24) + '.' + extension
            file_path = upload_dir / stored_name
            file_path.write_bytes(data)
            saved_paths.append(file_path)
            if step_run_id is not None:
                db.session.add(StepRunScreenshot(
                    step_run_id=step_run_id, user_id=user_id, stored_name=stored_name,
                    original_name=original_name, mime_type=mime_type, size_bytes=len(data)
                ))
            elif test_step_id is not None:
                db.session.add(TestStepScreenshot(
                    test_step_id=test_step_id, user_id=user_id, stored_name=stored_name,
                    original_name=original_name, mime_type=mime_type, size_bytes=len(data)
                ))
    except Exception:
        for file_path in saved_paths:
            file_path.unlink(missing_ok=True)
        raise
    return saved_paths


def step_status_summary(step_runs):
    statuses = [step_run.status for step_run in step_runs]
    if 'FAIL' in statuses:
        return 'FAIL'
    if 'SKIP' in statuses:
        return 'SKIP'
    return 'PASS'


def ensure_test_version(test):
    """Создаёт v1 для существующего теста, если история версий ещё пустая."""
    version = TestCaseVersion.query.filter_by(test_case_id=test.id).order_by(
        TestCaseVersion.version_number.desc()
    ).first()
    if version:
        return version

    version = TestCaseVersion(
        test_case_id=test.id,
        version_number=1,
        title=test.title,
        precondition=test.precondition or '',
        steps=test.steps or '',
        expected_result=test.expected_result or '',
        user_id=current_user.id,
    )
    db.session.add(version)
    db.session.commit()
    return version


def create_test_version(test):
    latest = TestCaseVersion.query.filter_by(test_case_id=test.id).order_by(
        TestCaseVersion.version_number.desc()
    ).first()
    version_number = (latest.version_number + 1) if latest else 1
    version = TestCaseVersion(
        test_case_id=test.id,
        version_number=version_number,
        title=test.title,
        precondition=test.precondition or '',
        steps=test.steps or '',
        expected_result=test.expected_result or '',
        user_id=current_user.id,
    )
    db.session.add(version)
    return version


@main_bp.route('/')
def index():
    if current_user.is_authenticated and not current_app.config.get('DEMO_MODE'):
        return redirect(url_for('main.dashboard'))
    return render_template('index.html')


@main_bp.route('/docs')
@login_required
def documentation():
    page = request.args.get('page', 'guide')
    if page not in ['guide', 'faq', 'selenium']:
        page = 'guide'

    documents = {
        'guide': ('📘 Руководство пользователя', 'docs/user-guide.md'),
        'faq': ('❓ Частые вопросы', 'docs/faq.md'),
        'selenium': ('🤖 Автоматизация (Selenium)', 'docs/selenium-guide.md'),
    }

    title, path = documents[page]

    try:
        with open(path, 'r', encoding='utf-8') as file:
            source = file.read()
    except FileNotFoundError:
        flash('Документация временно недоступна.', 'warning')
        return redirect(url_for('main.dashboard'))

    content = markdown(
    source,
    extensions=['extra', 'toc'],
    extension_configs={'toc': {'slugify': slugify_unicode}}
)
    return render_template('documentation.html', title=title, content=content, current_page=page)


@main_bp.route('/dashboard')
@login_required
def dashboard():
    projects = Project.query.filter_by(user_id=current_user.id).order_by(Project.created_at.desc()).limit(5).all()
    status_filter = request.args.get('status', '').upper()
    if status_filter not in ['PASS', 'FAIL', 'SKIP']:
        status_filter = None

    runs_query = TestRun.query.filter_by(user_id=current_user.id)
    if status_filter:
        runs_query = runs_query.filter_by(status=status_filter)
    runs = runs_query.order_by(TestRun.timestamp.desc()).limit(20).all()

    stats = {
        'PASS': TestRun.query.filter_by(user_id=current_user.id, status='PASS').count(),
        'FAIL': TestRun.query.filter_by(user_id=current_user.id, status='FAIL').count(),
        'SKIP': TestRun.query.filter_by(user_id=current_user.id, status='SKIP').count(),
    }
    stats['TOTAL'] = sum(stats.values())
    return render_template('dashboard.html', projects=projects, runs=runs, stats=stats,
                           status_filter=status_filter)


@main_bp.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        company_name = request.form.get('company_name', '').strip()
        if len(company_name) > 100:
            flash('Название компании должно быть не длиннее 100 символов.', 'danger')
        else:
            current_user.company_name = company_name or None
            db.session.commit()
            flash('Профиль сохранён.', 'success')
            return redirect(url_for('main.profile'))

    projects = Project.query.filter_by(user_id=current_user.id).order_by(Project.created_at.desc()).all()
    project_ids = [project.id for project in projects]
    test_count = TestCase.query.filter(TestCase.project_id.in_(project_ids)).count() if project_ids else 0
    stats = {
        'PASS': TestRun.query.filter_by(user_id=current_user.id, status='PASS').count(),
        'FAIL': TestRun.query.filter_by(user_id=current_user.id, status='FAIL').count(),
        'SKIP': TestRun.query.filter_by(user_id=current_user.id, status='SKIP').count(),
    }
    stats['TOTAL'] = sum(stats.values())
    recent_tickets = FeedbackTicket.query.filter_by(user_id=current_user.id).order_by(
        FeedbackTicket.updated_at.desc()
    ).limit(5).all()
    return render_template(
        'profile.html', projects=projects, test_count=test_count,
        stats=stats, recent_tickets=recent_tickets
    )


@main_bp.route('/projects')
@login_required
def projects():
    search = request.args.get('q', '').strip()[:100]
    sort = request.args.get('sort', 'newest')
    page = request.args.get('page', 1, type=int) or 1
    per_page = 25

    projects_query = db.session.query(
        Project,
        db.func.count(TestCase.id).label('test_count')
    ).outerjoin(
        TestCase, TestCase.project_id == Project.id
    ).filter(
        Project.user_id == current_user.id
    ).group_by(Project.id)

    if search:
        projects_query = projects_query.filter(Project.name.ilike(f'%{search}%'))

    if sort == 'name':
        projects_query = projects_query.order_by(Project.name.asc(), Project.id.asc())
    elif sort == 'name_desc':
        projects_query = projects_query.order_by(Project.name.desc(), Project.id.desc())
    else:
        sort = 'newest'
        projects_query = projects_query.order_by(Project.created_at.desc(), Project.id.desc())

    pagination = projects_query.paginate(page=page, per_page=per_page, error_out=False)
    return render_template(
        'projects.html',
        pagination=pagination,
        projects=pagination.items,
        search=search,
        sort=sort
    )


@main_bp.route('/projects/create', methods=['GET', 'POST'])
@login_required
def create_project():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        if name:
            project = Project(name=name, user_id=current_user.id)
            db.session.add(project)
            db.session.commit()
            flash('Проект создан!', 'success')
            return redirect(url_for('main.projects'))
        flash('Введите название', 'danger')
    return render_template('create_project.html')


@main_bp.route('/project/<int:project_id>')
@login_required
def project_detail(project_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    tests = TestCase.query.filter_by(project_id=project.id).all()
    for test in tests:
        ensure_test_version(test)
    return render_template('project_detail.html', project=project, tests=tests)


@main_bp.route('/project/<int:project_id>/delete', methods=['POST'])
@login_required
def delete_project(project_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))

    # Collect all related screenshot paths before bulk deletes, which bypass ORM cascades.
    test_ids = [
        test_id for (test_id,) in db.session.query(TestCase.id)
        .filter_by(project_id=project.id).all()
    ]
    screenshot_names = []
    if test_ids:
        step_ids = [
            step_id for (step_id,) in db.session.query(TestStep.id)
            .filter(TestStep.test_case_id.in_(test_ids)).all()
        ]
        run_ids = [
            run_id for (run_id,) in db.session.query(TestRun.id)
            .filter(TestRun.test_case_id.in_(test_ids)).all()
        ]
        dataset_ids = [
            dataset_id for (dataset_id,) in db.session.query(TestDataSet.id)
            .filter(TestDataSet.test_case_id.in_(test_ids)).all()
        ]
        # Bulk deletes bypass ORM cascades: remove parameterization records explicitly.
        TestDataBatch.query.filter(
            TestDataBatch.test_case_id.in_(test_ids)
        ).delete(synchronize_session=False)
        if dataset_ids:
            TestDataRow.query.filter(
                TestDataRow.dataset_id.in_(dataset_ids)
            ).delete(synchronize_session=False)
            TestDataColumn.query.filter(
                TestDataColumn.dataset_id.in_(dataset_ids)
            ).delete(synchronize_session=False)
            TestDataSet.query.filter(
                TestDataSet.id.in_(dataset_ids)
            ).delete(synchronize_session=False)
        step_run_ids = []
        if run_ids:
            step_run_ids = [
                step_run_id for (step_run_id,) in db.session.query(StepRun.id)
                .filter(StepRun.test_run_id.in_(run_ids)).all()
            ]

        if step_ids:
            screenshot_names.extend(
                name for (name,) in db.session.query(TestStepScreenshot.stored_name)
                .filter(TestStepScreenshot.test_step_id.in_(step_ids)).all()
            )
            TestStepScreenshot.query.filter(
                TestStepScreenshot.test_step_id.in_(step_ids)
            ).delete(synchronize_session=False)

        if step_run_ids:
            screenshot_names.extend(
                name for (name,) in db.session.query(StepRunScreenshot.stored_name)
                .filter(StepRunScreenshot.step_run_id.in_(step_run_ids)).all()
            )
            StepRunScreenshot.query.filter(
                StepRunScreenshot.step_run_id.in_(step_run_ids)
            ).delete(synchronize_session=False)
            StepRun.query.filter(StepRun.id.in_(step_run_ids)).delete(synchronize_session=False)

        if run_ids:
            # Snapshot FK is non-nullable and has no ON DELETE CASCADE.
            TestRunDataSnapshot.query.filter(
                TestRunDataSnapshot.test_run_id.in_(run_ids)
            ).delete(synchronize_session=False)
            TestRun.query.filter(TestRun.id.in_(run_ids)).delete(synchronize_session=False)
        if step_ids:
            TestStep.query.filter(TestStep.id.in_(step_ids)).delete(synchronize_session=False)
        TestCaseVersion.query.filter(
            TestCaseVersion.test_case_id.in_(test_ids)
        ).delete(synchronize_session=False)
        TestCase.query.filter(TestCase.id.in_(test_ids)).delete(synchronize_session=False)

    db.session.delete(project)
    db.session.commit()

    # Remove files only after the database transaction succeeds.
    upload_dir = Path(current_app.instance_path) / 'step-screenshots'
    for stored_name in set(screenshot_names):
        if not stored_name or Path(stored_name).name != stored_name:
            current_app.logger.warning('Skipping invalid screenshot filename during project deletion')
            continue
        try:
            (upload_dir / stored_name).unlink(missing_ok=True)
        except OSError:
            current_app.logger.exception(
                'Could not remove screenshot file after project deletion'
            )

    flash('Проект и все его тест-кейсы удалены.', 'success')
    return redirect(url_for('main.projects'))


@main_bp.route('/project/<int:project_id>/test/<int:test_id>')
@login_required
def test_detail(project_id, test_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    steps = ensure_test_steps(test)
    current_version = ensure_test_version(test)
    versions = TestCaseVersion.query.filter_by(test_case_id=test.id).order_by(
        TestCaseVersion.version_number.desc()
    ).all()
    data_sets = TestDataSet.query.filter_by(test_case_id=test.id).order_by(
        TestDataSet.created_at.asc()
    ).all()
    return render_template('test_detail.html', project=project, test=test, steps=steps,
                           status_labels=STATUS_LABELS, current_version=current_version,
                           versions=versions, data_sets=data_sets)



@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data', methods=['GET'])
@login_required
def test_data_sets(project_id, test_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    datasets = TestDataSet.query.filter_by(test_case_id=test.id).order_by(
        TestDataSet.created_at.asc()
    ).all()
    return render_template('test_data.html', project=project, test=test, datasets=datasets)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rename', methods=['POST'])
@login_required
def rename_test_data_set(project_id, test_id, dataset_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    name = request.form.get('dataset_name', '').strip()
    if not name or len(name) > 120:
        flash('Укажите название набора данных (до 120 символов).', 'danger')
        return redirect(target)
    dataset.name = name
    db.session.commit()
    flash('Название набора данных обновлено. История запусков не изменена.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/create', methods=['POST'])
@login_required
def create_test_data_set(project_id, test_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    name = request.form.get('dataset_name', '').strip()
    keys = [value.strip() for value in request.form.getlist('column_key[]')]
    submitted_labels = [value.strip() for value in request.form.getlist('column_label[]')]
    labels = [
        submitted_labels[index] if index < len(submitted_labels) and submitted_labels[index] else key
        for index, key in enumerate(keys)
    ]
    secret_flags = [
        request.form.get(f'column_is_secret_{index}') == '1'
        for index in range(len(keys))
    ]
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    if any(secret_flags) and not current_app.config.get('TEST_DATA_ENCRYPTION_KEY'):
        flash('Секретные параметры доступны после настройки TEST_DATA_ENCRYPTION_KEY на сервере.', 'danger')
        return redirect(target)

    if not name or len(name) > 120:
        flash('Укажите название набора данных (до 120 символов).', 'danger')
        return redirect(target)
    if not keys or len(keys) > 30 or len(keys) != len(labels):
        flash('Добавьте от 1 до 30 корректных параметров.', 'danger')
        return redirect(target)
    if any(not re.fullmatch(r'[^\W\d]\w*(?:[ -]\w+)*', key) for key in keys):
        flash('Название параметра должно начинаться с буквы и может содержать буквы, цифры, пробелы, дефисы и подчёркивания.', 'danger')
        return redirect(target)
    sensitive_pattern = r'(password|passwd|secret|token|api[_-]?key|access[_-]?key|парол(?:ь|я|ей|ям|ями)?|токен(?:ы|а|ов|у|ом)?|секрет(?:ы|а|ов)?|ключ(?:и|а|ей|у|ом)?(?:[ _-]?api)?|ключ[ _-]?доступа)'
    if any(
        re.search(sensitive_pattern, key, re.IGNORECASE) and not secret_flags[index]
        for index, key in enumerate(keys)
    ):
        flash('Колонки с паролями, токенами и ключами необходимо отметить как секретные.', 'danger')
        return redirect(target)
    if len(keys) != len(set(keys)):
        flash('Имена переменных в одном наборе должны быть уникальными.', 'danger')
        return redirect(target)
    if any(not label or len(label) > 120 for label in labels):
        flash('Укажите название каждой колонки (до 120 символов).', 'danger')
        return redirect(target)

    dataset = TestDataSet(test_case_id=test.id, name=name)
    db.session.add(dataset)
    db.session.flush()
    for position, (key, label) in enumerate(zip(keys, labels)):
        db.session.add(TestDataColumn(
            dataset_id=dataset.id, key=key, label=label,
            position=position, is_secret=secret_flags[position]
        ))
    db.session.commit()
    flash('Набор тестовых данных создан.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/columns/add', methods=['POST'])
@login_required
def add_test_data_column(project_id, test_id, dataset_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    key = request.form.get('column_key', '').strip()
    label = request.form.get('column_label', '').strip() or key
    is_secret = request.form.get('is_secret') == '1'

    if len(dataset.columns) >= 30:
        flash('В одном наборе можно создать не более 30 параметров.', 'danger')
        return redirect(target)
    if not re.fullmatch(r'[^\W\d]\w*(?:[ -]\w+)*', key):
        flash('Название параметра должно начинаться с буквы и может содержать буквы, цифры, пробелы, дефисы и подчёркивания.', 'danger')
        return redirect(target)
    sensitive_pattern = r'(password|passwd|secret|token|api[_-]?key|access[_-]?key|парол(?:ь|я|ей|ям|ями)?|токен(?:ы|а|ов|у|ом)?|секрет(?:ы|а|ов)?|ключ(?:и|а|ей|у|ом)?(?:[ _-]?api)?|ключ[ _-]?доступа)'
    if re.search(sensitive_pattern, key, re.IGNORECASE) and not is_secret:
        flash('Колонки с паролями, токенами и ключами необходимо отметить как секретные.', 'danger')
        return redirect(target)
    if not label or len(label) > 120:
        flash('Укажите название колонки (до 120 символов).', 'danger')
        return redirect(target)
    if TestDataColumn.query.filter_by(dataset_id=dataset.id, key=key).first():
        flash('Переменная с таким именем уже существует.', 'danger')
        return redirect(target)
    if is_secret:
        try:
            encrypt_secret_values({'_key_check': 'configured'})
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(target)

    db.session.add(TestDataColumn(
        dataset_id=dataset.id, key=key, label=label,
        position=len(dataset.columns), is_secret=is_secret
    ))
    db.session.commit()
    flash('Параметр добавлен. В существующих строках её значение пока пустое.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/columns/<int:column_id>/edit', methods=['POST'])
@login_required
def edit_test_data_column(project_id, test_id, dataset_id, column_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    column = TestDataColumn.query.filter_by(id=column_id, dataset_id=dataset.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    new_key = request.form.get('column_key', '').strip()
    new_label = request.form.get('column_label', '').strip()

    if not re.fullmatch(r'[^\W\d]\w*(?:[ -]\w+)*', new_key):
        flash('Название параметра должно начинаться с буквы и может содержать буквы, цифры, пробелы, дефисы и подчёркивания.', 'danger')
        return redirect(target)
    sensitive_pattern = r'(password|passwd|secret|token|api[_-]?key|access[_-]?key|парол(?:ь|я|ей|ям|ями)?|токен(?:ы|а|ов|у|ом)?|секрет(?:ы|а|ов)?|ключ(?:и|а|ей|у|ом)?(?:[ _-]?api)?|ключ[ _-]?доступа)'
    if re.search(sensitive_pattern, new_key, re.IGNORECASE) and not column.is_secret:
        flash('Колонки с паролями, токенами и ключами должны быть секретными.', 'danger')
        return redirect(target)
    if not new_label or len(new_label) > 120:
        flash('Укажите название колонки (до 120 символов).', 'danger')
        return redirect(target)
    duplicate = TestDataColumn.query.filter(
        TestDataColumn.dataset_id == dataset.id,
        TestDataColumn.key == new_key,
        TestDataColumn.id != column.id,
    ).first()
    if duplicate:
        flash('Переменная с таким именем уже существует.', 'danger')
        return redirect(target)

    old_key = column.key
    if new_key != old_key:
        if column.is_secret:
            try:
                for row in dataset.rows:
                    secret_values = decrypt_secret_values(row.encrypted_values_json)
                    if old_key in secret_values:
                        secret_values[new_key] = secret_values.pop(old_key)
                        row.encrypted_values_json = encrypt_secret_values(secret_values)
            except ValueError as error:
                if current_app.config.get('DEMO_MODE', False):
                    current_app.logger.warning('Public demo test-run validation rejected: %s', error)
                db.session.rollback()
                flash(str(error), 'danger')
                return redirect(target)
        else:
            for row in dataset.rows:
                values = dict(row.values_json or {})
                if old_key in values:
                    values[new_key] = values.pop(old_key)
                    row.values_json = values
        column.key = new_key

    column.label = new_label
    db.session.commit()
    flash('Параметр обновлён. История ранее выполненных запусков не меняется.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/columns/<int:column_id>/delete', methods=['POST'])
@login_required
def delete_test_data_column(project_id, test_id, dataset_id, column_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    column = TestDataColumn.query.filter_by(id=column_id, dataset_id=dataset.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    if len(dataset.columns) <= 1:
        flash('В наборе должна остаться хотя бы одна колонка.', 'warning')
        return redirect(target)

    try:
        for row in dataset.rows:
            if column.is_secret:
                secret_values = decrypt_secret_values(row.encrypted_values_json)
                secret_values.pop(column.key, None)
                row.encrypted_values_json = encrypt_secret_values(secret_values)
            else:
                values = dict(row.values_json or {})
                values.pop(column.key, None)
                row.values_json = values
    except ValueError as error:
        db.session.rollback()
        flash(str(error), 'danger')
        return redirect(target)

    db.session.delete(column)
    db.session.commit()
    flash('Параметр удалён из текущего набора. Исторические снимки запусков не изменены.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/create', methods=['POST'])
@login_required
def create_test_data_row(project_id, test_id, dataset_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    name = request.form.get('row_name', '').strip()
    if not name or len(name) > 120:
        flash('Укажите название строки данных (до 120 символов).', 'danger')
        return redirect(target)
    if len(dataset.rows) >= 500:
        flash('В одном наборе можно создать не более 500 строк.', 'danger')
        return redirect(target)
    values = {}
    secret_values = {}
    for column in dataset.columns:
        field_name = f'secret_value_{column.id}' if column.is_secret else f'value_{column.id}'
        value = request.form.get(field_name, '')
        if len(value) > 10000:
            flash(f'Значение «{column.label}» превышает 10 000 символов.', 'danger')
            return redirect(target)
        if column.is_secret:
            if value:
                secret_values[column.key] = value
        else:
            values[column.key] = value
    try:
        encrypted_values = encrypt_secret_values(secret_values)
    except Exception:
        current_app.logger.exception('Could not encrypt test-data secrets')
        flash('Не удалось безопасно сохранить секретные данные. Проверьте настройки шифрования.', 'danger')
        return redirect(target)
    db.session.add(TestDataRow(
        dataset_id=dataset.id, name=name, values_json=values,
        encrypted_values_json=encrypted_values,
        is_enabled=True, position=len(dataset.rows)
    ))
    db.session.commit()
    flash('Строка тестовых данных добавлена.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/<int:row_id>/duplicate', methods=['POST'])
@login_required
def duplicate_test_data_row(project_id, test_id, dataset_id, row_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    source = TestDataRow.query.filter_by(id=row_id, dataset_id=dataset.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)

    if len(dataset.rows) >= 500:
        flash('В одном наборе можно создать не более 500 вариантов.', 'danger')
        return redirect(target)

    requested_name = request.form.get('row_name', '').strip()
    new_name = requested_name or f'{source.name} — копия'
    if not new_name or len(new_name) > 120:
        flash('Название копии должно содержать не более 120 символов.', 'danger')
        return redirect(target)

    # Copy ciphertext as-is: secrets are never decrypted or rendered during duplication.
    duplicate = TestDataRow(
        dataset_id=dataset.id,
        name=new_name,
        values_json=dict(source.values_json or {}),
        encrypted_values_json=source.encrypted_values_json,
        is_enabled=False,
        position=max((row.position for row in dataset.rows), default=-1) + 1,
    )
    db.session.add(duplicate)
    db.session.commit()
    flash('Вариант скопирован. Новая копия отключена — проверьте её перед запуском.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/<int:row_id>/edit', methods=['POST'])
@login_required
def edit_test_data_row(project_id, test_id, dataset_id, row_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    row = TestDataRow.query.filter_by(id=row_id, dataset_id=dataset.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)
    name = request.form.get('row_name', '').strip()
    if not name or len(name) > 120:
        flash('Укажите название строки данных (до 120 символов).', 'danger')
        return redirect(target)
    values = {}
    try:
        secret_values = decrypt_secret_values(row.encrypted_values_json)
    except ValueError as error:
        flash(str(error), 'danger')
        return redirect(target)
    for column in dataset.columns:
        if column.is_secret:
            value = request.form.get(f'secret_value_{column.id}', '')
            if len(value) > 10000:
                flash(f'Значение «{column.label}» превышает 10 000 символов.', 'danger')
                return redirect(target)
            if request.form.get(f'clear_secret_{column.id}') == '1':
                secret_values.pop(column.key, None)
            elif value:
                secret_values[column.key] = value
        else:
            value = request.form.get(f'value_{column.id}', '')
            if len(value) > 10000:
                flash(f'Значение «{column.label}» превышает 10 000 символов.', 'danger')
                return redirect(target)
            values[column.key] = value
    try:
        encrypted_values = encrypt_secret_values(secret_values)
    except Exception:
        current_app.logger.exception('Could not encrypt edited test-data secrets')
        flash('Не удалось безопасно сохранить секретные данные. Проверьте настройки шифрования.', 'danger')
        return redirect(target)
    row.name = name
    row.values_json = values
    row.encrypted_values_json = encrypted_values
    db.session.commit()
    flash('Строка тестовых данных обновлена.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/<int:row_id>/toggle', methods=['POST'])
@login_required
def toggle_test_data_row(project_id, test_id, dataset_id, row_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    row = TestDataRow.query.filter_by(id=row_id, dataset_id=dataset.id).first_or_404()
    row.is_enabled = request.form.get('is_enabled') == '1'
    db.session.commit()
    flash('Статус строки обновлён.', 'success')
    return redirect(url_for('main.test_data_sets', project_id=project.id, test_id=test.id))


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/bulk-status', methods=['POST'])
@login_required
def bulk_update_test_data_rows(project_id, test_id, dataset_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    target = url_for('main.test_data_sets', project_id=project.id, test_id=test.id)

    row_ids = set()
    for raw_id in request.form.getlist('row_ids[]'):
        try:
            row_ids.add(int(raw_id))
        except (TypeError, ValueError):
            flash('Некорректный список вариантов.', 'danger')
            return redirect(target)

    if not row_ids:
        flash('Выберите хотя бы один вариант.', 'warning')
        return redirect(target)
    if len(row_ids) > 500:
        flash('За один раз можно изменить не более 500 вариантов.', 'danger')
        return redirect(target)

    status = request.form.get('is_enabled')
    if status not in {'0', '1'}:
        flash('Неизвестная операция.', 'danger')
        return redirect(target)

    rows = TestDataRow.query.filter(
        TestDataRow.dataset_id == dataset.id,
        TestDataRow.id.in_(row_ids),
    ).all()
    if len(rows) != len(row_ids):
        flash('Некоторые выбранные варианты не найдены в этом наборе.', 'danger')
        return redirect(target)

    enabled = status == '1'
    for row in rows:
        row.is_enabled = enabled
    db.session.commit()
    flash(f'Обновлён статус вариантов: {len(rows)}.', 'success')
    return redirect(target)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/<int:row_id>/delete', methods=['POST'])
@login_required
def delete_test_data_row(project_id, test_id, dataset_id, row_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    row = TestDataRow.query.filter_by(id=row_id, dataset_id=dataset.id).first_or_404()
    db.session.delete(row)
    db.session.commit()
    flash('Строка удалена. Исторические результаты сохраняются.', 'success')
    return redirect(url_for('main.test_data_sets', project_id=project.id, test_id=test.id))


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/delete', methods=['POST'])
@login_required
def delete_test_data_set(project_id, test_id, dataset_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    db.session.delete(dataset)
    db.session.commit()
    flash('Набор удалён. Исторические результаты и снимки данных сохраняются.', 'success')
    return redirect(url_for('main.test_data_sets', project_id=project.id, test_id=test.id))


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/versions/<int:version_number>')
@login_required
def test_version_detail(project_id, test_id, version_number):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    version = TestCaseVersion.query.filter_by(
        test_case_id=test.id, version_number=version_number
    ).first_or_404()
    version_steps = [line.strip() for line in (version.steps or '').splitlines() if line.strip()]
    version_expected = [line.strip() for line in (version.expected_result or '').splitlines() if line.strip()]
    return render_template('test_version_detail.html', project=project, test=test,
                           version=version, version_steps=version_steps,
                           version_expected=version_expected)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/versions/compare')
@login_required
def compare_test_versions(project_id, test_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    versions = TestCaseVersion.query.filter_by(test_case_id=test.id).order_by(
        TestCaseVersion.version_number.asc()
    ).all()
    if len(versions) < 2:
        flash('Для сравнения нужны как минимум две версии тест-кейса.', 'warning')
        return redirect(url_for('main.test_detail', project_id=project.id, test_id=test.id))

    version_by_number = {version.version_number: version for version in versions}
    try:
        old_number = int(request.args.get('older', ''))
        new_number = int(request.args.get('newer', ''))
    except (TypeError, ValueError):
        old_number, new_number = versions[-2].version_number, versions[-1].version_number

    if old_number == new_number or old_number not in version_by_number or new_number not in version_by_number:
        flash('Выберите две разные существующие версии.', 'danger')
        return redirect(url_for('main.test_detail', project_id=project.id, test_id=test.id))

    # Keep the comparison left-to-right in chronological order even if the
    # user selected the versions in reverse order.
    if old_number > new_number:
        old_number, new_number = new_number, old_number

    older = version_by_number[old_number]
    newer = version_by_number[new_number]
    fields = [
        {'label': 'Название', 'older': older.title or '', 'newer': newer.title or ''},
        {'label': 'Предусловие', 'older': older.precondition or '', 'newer': newer.precondition or ''},
    ]
    for field in fields:
        field['changed'] = field['older'] != field['newer']

    old_actions = [line.strip() for line in (older.steps or '').splitlines()]
    new_actions = [line.strip() for line in (newer.steps or '').splitlines()]
    old_expected = [line.strip() for line in (older.expected_result or '').splitlines()]
    new_expected = [line.strip() for line in (newer.expected_result or '').splitlines()]
    step_comparisons = []
    for index in range(max(len(old_actions), len(new_actions), len(old_expected), len(new_expected))):
        old_action = old_actions[index] if index < len(old_actions) else ''
        new_action = new_actions[index] if index < len(new_actions) else ''
        old_result = old_expected[index] if index < len(old_expected) else ''
        new_result = new_expected[index] if index < len(new_expected) else ''
        old_present = index < len(old_actions) or index < len(old_expected)
        new_present = index < len(new_actions) or index < len(new_expected)
        if not old_present:
            state = 'added'
        elif not new_present:
            state = 'removed'
        elif old_action != new_action or old_result != new_result:
            state = 'changed'
        else:
            state = 'same'
        step_comparisons.append({
            'number': index + 1,
            'older_action': old_action,
            'newer_action': new_action,
            'older_expected': old_result,
            'newer_expected': new_result,
            'state': state,
        })

    return render_template(
        'test_version_compare.html', project=project, test=test, versions=versions,
        older=older, newer=newer, fields=fields, step_comparisons=step_comparisons
    )


def _save_inline_test_data_sets(test, form):
    """Create optional data sets atomically with a new test case."""
    raw_count = (form.get('data_set_count') or '0').strip()
    try:
        dataset_count = int(raw_count)
    except (TypeError, ValueError):
        raise ValueError('Некорректное количество наборов тестовых данных.')
    if dataset_count < 0 or dataset_count > 10:
        raise ValueError('При создании теста можно добавить не более 10 наборов данных.')
    if dataset_count == 0:
        return

    # Backward compatibility for clients that still submit the former compact
    # single-table payload without explicit dataset/row names.
    legacy_single_table = (
        dataset_count == 1
        and not (form.get('data_0_name') or '').strip()
        and not form.getlist('data_0_row_name[]')
    )
    default_dataset_raw = (
        form.get('default_data_set_index') or ('0' if legacy_single_table else '')
    ).strip()
    try:
        default_dataset_index = int(default_dataset_raw) if default_dataset_raw else None
    except ValueError:
        raise ValueError('Некорректный выбор основного набора данных.')
    if default_dataset_index is not None and not 0 <= default_dataset_index < dataset_count:
        raise ValueError('Выбранный основной набор данных не существует.')

    sensitive_pattern = (
        r'(password|passwd|secret|token|api[_-]?key|access[_-]?key|'
        r'парол(?:ь|я|ей|ям|ями)?|токен(?:ы|а|ов|у|ом)?|'
        r'секрет(?:ы|а|ов)?|ключ(?:и|а|ей|у|ом)?(?:[ _-]?api)?|ключ[ _-]?доступа)'
    )

    for dataset_index in range(dataset_count):
        prefix = f'data_{dataset_index}_'
        name = (
            form.get(prefix + 'name')
            or ('Основные параметры' if legacy_single_table and dataset_index == 0 else '')
        ).strip()
        keys = [value.strip() for value in form.getlist(prefix + 'column_key[]')]
        submitted_labels = [value.strip() for value in form.getlist(prefix + 'column_label[]')]
        labels = [
            submitted_labels[index] if index < len(submitted_labels) and submitted_labels[index] else key
            for index, key in enumerate(keys)
        ]
        secret_flags = [
            form.get(prefix + f'column_is_secret_{index}') == '1'
            for index in range(len(keys))
        ]
        if not name or len(name) > 120:
            raise ValueError(f'Укажите название набора данных №{dataset_index + 1} (до 120 символов).')
        if not keys or len(keys) > 30 or len(keys) != len(labels):
            raise ValueError(f'В наборе «{name}» добавьте от 1 до 30 параметров.')
        if any(not re.fullmatch(r'[^\W\d]\w*(?:[ -]\w+)*', key) for key in keys):
            raise ValueError(f'В наборе «{name}» есть некорректное имя параметра.')
        if len(keys) != len(set(keys)):
            raise ValueError(f'В наборе «{name}» имена параметров должны быть уникальными.')
        if any(not label or len(label) > 120 for label in labels):
            raise ValueError(f'Укажите подпись каждого параметра в наборе «{name}».')
        if any(
            re.search(sensitive_pattern, key, re.IGNORECASE) and not secret_flags[index]
            for index, key in enumerate(keys)
        ):
            raise ValueError(
                f'Параметры с паролями, токенами и ключами в наборе «{name}» должны быть отмечены как секретные.'
            )
        if any(secret_flags) and not current_app.config.get('TEST_DATA_ENCRYPTION_KEY'):
            raise ValueError(
                'Секретные параметры нельзя сохранить: на сервере не настроен TEST_DATA_ENCRYPTION_KEY.'
            )

        row_names = [value.strip() for value in form.getlist(prefix + 'row_name[]')]
        if legacy_single_table and dataset_index == 0 and not row_names:
            row_names = ['Значения по умолчанию']
        if len(row_names) > 500:
            raise ValueError(f'В наборе «{name}» допускается не более 500 строк.')
        if any(not row_name or len(row_name) > 120 for row_name in row_names):
            raise ValueError(f'Укажите название каждой строки данных в наборе «{name}» (до 120 символов).')

        default_row_raw = (
            form.get(prefix + 'default_row_index')
            or ('0' if legacy_single_table and row_names else '')
        ).strip()
        try:
            default_row_index = int(default_row_raw) if default_row_raw else None
        except ValueError:
            raise ValueError(f'Некорректный выбор строки по умолчанию в наборе «{name}».')
        if default_row_index is not None and not 0 <= default_row_index < len(row_names):
            raise ValueError(f'Выбранная строка по умолчанию в наборе «{name}» не существует.')

        dataset = TestDataSet(
            test_case_id=test.id,
            name=name,
            is_default=(dataset_index == default_dataset_index),
        )
        db.session.add(dataset)
        db.session.flush()
        columns = []
        for position, (key, label) in enumerate(zip(keys, labels)):
            column = TestDataColumn(
                dataset_id=dataset.id,
                key=key,
                label=label,
                position=position,
                is_secret=secret_flags[position],
            )
            db.session.add(column)
            columns.append(column)
        db.session.flush()

        for row_index, row_name in enumerate(row_names):
            ordinary_values = {}
            secret_values = {}
            for column_index, column in enumerate(columns):
                value = (form.get(
                    prefix + f'row_{row_index}_value_{column_index}'
                ) or '')
                if len(value) > 10000:
                    raise ValueError(
                        f'Значение параметра «{column.label}» в наборе «{name}» превышает 10 000 символов.'
                    )
                if column.is_secret:
                    if value:
                        secret_values[column.key] = value
                else:
                    ordinary_values[column.key] = value
            try:
                encrypted_values = encrypt_secret_values(secret_values)
            except Exception:
                current_app.logger.warning(
                    'Could not encrypt inline test-data secrets during test creation'
                )
                raise ValueError(
                    'Не удалось безопасно сохранить секретные данные. Проверьте настройки шифрования.'
                ) from None
            db.session.add(TestDataRow(
                dataset_id=dataset.id,
                name=row_name,
                values_json=ordinary_values,
                encrypted_values_json=encrypted_values,
                is_enabled=True,
                is_default=(row_index == default_row_index),
                position=row_index,
            ))

def _update_inline_test_data_sets(test, form):
    """Update the compact parameter table in place without replacing history-linked IDs."""
    raw_count = (form.get('data_set_count') or '0').strip()
    try:
        dataset_count = int(raw_count)
    except (TypeError, ValueError):
        raise ValueError('Некорректные тестовые данные.')
    if dataset_count not in (0, 1):
        raise ValueError('Для тест-кейса допускается одна таблица параметров.')

    datasets = TestDataSet.query.filter_by(test_case_id=test.id).order_by(
        TestDataSet.created_at.asc(), TestDataSet.id.asc()
    ).all()
    if len(datasets) > 1:
        raise ValueError('У этого тест-кейса несколько старых наборов данных. Измените их через «Управлять наборами данных», чтобы ничего не потерять.')

    dataset = datasets[0] if datasets else None
    row = None
    existing_columns = []
    if dataset is not None:
        existing_columns = list(dataset.columns)
        rows = list(dataset.rows)
        batches = TestDataBatch.query.filter_by(dataset_id=dataset.id).count()
        if len(rows) > 1 or batches:
            raise ValueError('У этого тест-кейса есть несколько вариантов или пакетный запуск. Измените данные через «Управлять наборами данных», чтобы сохранить все варианты.')
        row = rows[0] if rows else None
        if not dataset.is_default or (
            row is not None and (not row.is_default or not row.is_enabled)
        ):
            raise ValueError('Этот набор или строка не отмечены как активные значения по умолчанию. Измените их через «Управлять наборами данных».')

    if dataset_count == 0:
        if dataset is None:
            return
        for snapshot in TestRunDataSnapshot.query.filter_by(dataset_id=dataset.id).all():
            snapshot.dataset_id = None
            snapshot.data_row_id = None
        db.session.delete(dataset)
        return

    keys = [value.strip() for value in form.getlist('data_0_column_key[]')]
    submitted_labels = [value.strip() for value in form.getlist('data_0_column_label[]')]
    labels = [
        submitted_labels[index] if index < len(submitted_labels) and submitted_labels[index] else key
        for index, key in enumerate(keys)
    ]
    if not keys or len(keys) > 30:
        raise ValueError('Добавьте от 1 до 30 параметров.')
    if any(not re.fullmatch(r'[^\W\d]\w*(?:[ -]\w+)*', key) for key in keys):
        raise ValueError('Имя параметра должно начинаться с буквы и содержать только буквы, цифры, пробелы, дефисы или подчёркивания.')
    if len(set(keys)) != len(keys):
        raise ValueError('Имена параметров должны быть уникальными.')
    if any(not label or len(label) > 120 for label in labels):
        raise ValueError('Название параметра должно быть не длиннее 120 символов.')

    sensitive_pattern = (
        r'(password|passwd|secret|token|api[_-]?key|access[_-]?key|'
        r'парол(?:ь|я|ей|ям|ями)?|токен(?:ы|а|ов|у|ом)?|'
        r'секрет(?:ы|а|ов)?|ключ(?:и|а|ей|у|ом)?(?:[ _-]?api)?|ключ[ _-]?доступа)'
    )
    secret_flags = [
        form.get(f'data_0_column_is_secret_{index}') == '1'
        for index in range(len(keys))
    ]
    if any(
        re.search(sensitive_pattern, key, re.IGNORECASE) and not secret_flags[index]
        for index, key in enumerate(keys)
    ):
        raise ValueError('Пароли, токены и ключи необходимо отметить как секретные.')
    if any(secret_flags) and not current_app.config.get('TEST_DATA_ENCRYPTION_KEY'):
        raise ValueError('Секретные параметры нельзя сохранить: на сервере не настроено шифрование.')

    existing_by_id = {column.id: column for column in existing_columns}
    submitted_ids = []
    for raw_id in form.getlist('data_0_column_id[]'):
        raw_id = (raw_id or '').strip()
        if not raw_id:
            submitted_ids.append(None)
            continue
        try:
            column_id = int(raw_id)
        except ValueError:
            raise ValueError('Некорректный идентификатор параметра.')
        if column_id not in existing_by_id or column_id in submitted_ids:
            raise ValueError('Список параметров устарел. Обновите страницу и попробуйте снова.')
        submitted_ids.append(column_id)
    if len(submitted_ids) != len(keys):
        raise ValueError('Некорректный список параметров.')

    retained_ids = {column_id for column_id in submitted_ids if column_id is not None}
    original_column_keys = {column.id: column.key for column in existing_columns}
    # Move current keys out of the unique namespace before applying renames,
    # allowing safe key swaps and replacement of a removed key in one request.
    for existing_column in existing_columns:
        existing_column.key = f'__pending_edit_{existing_column.id}__'
        if existing_column.id not in retained_ids:
            db.session.delete(existing_column)
    db.session.flush()

    try:
        old_secret_values = decrypt_secret_values(row.encrypted_values_json) if row else {}
    except ValueError:
        raise ValueError('Не удалось расшифровать сохранённые секреты. Данные не изменены; проверьте ключ шифрования.') from None

    if dataset is None:
        dataset = TestDataSet(test_case_id=test.id, name='Основные параметры', is_default=True)
        db.session.add(dataset)
        db.session.flush()
    else:
        dataset.name = 'Основные параметры'

    ordinary_values = {}
    secret_values = {}
    for index, (key, label, is_secret) in enumerate(zip(keys, labels, secret_flags)):
        column_id = submitted_ids[index]
        value = form.get(f'data_0_row_0_value_{index}', '')
        if len(value) > 10000:
            raise ValueError(f'Значение параметра «{label}» превышает 10 000 символов.')

        column = existing_by_id.get(column_id) if column_id else None
        if column is not None:
            if bool(column.is_secret) != bool(is_secret):
                raise ValueError('Нельзя менять тип уже существующего параметра (обычный/секретный). Удалите его и создайте новый.')
            old_key = original_column_keys[column.id]
            column.key = key
            column.label = label
            column.position = index
            if is_secret:
                previous_secret = old_secret_values.get(old_key, '')
                if form.get(f'data_0_row_0_clear_secret_{index}') == '1':
                    previous_secret = ''
                secret_value = value if value else previous_secret
                if secret_value:
                    secret_values[key] = secret_value
            else:
                ordinary_values[key] = value
        else:
            column = TestDataColumn(
                dataset_id=dataset.id, key=key, label=label,
                position=index, is_secret=is_secret
            )
            db.session.add(column)
            if is_secret:
                if value:
                    secret_values[key] = value
            else:
                ordinary_values[key] = value

    try:
        encrypted_values = encrypt_secret_values(secret_values)
    except Exception:
        current_app.logger.warning('Could not encrypt simple test-data secrets during test editing')
        raise ValueError('Не удалось безопасно сохранить секретные данные. Проверьте настройки шифрования.') from None

    if row is None:
        row = TestDataRow(
            dataset_id=dataset.id, name='Значения по умолчанию',
            is_enabled=True, is_default=True, position=0
        )
        db.session.add(row)
    row.name = 'Значения по умолчанию'
    row.position = 0
    row.values_json = ordinary_values
    row.encrypted_values_json = encrypted_values


@main_bp.route('/project/<int:project_id>/create_test', methods=['GET', 'POST'])
@login_required
def create_test(project_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        precondition = request.form.get('precondition', '').strip()
        actions = request.form.getlist('step_action[]')
        expected_results = request.form.getlist('step_expected[]')
        pairs = [(a.strip(), e.strip()) for a, e in zip(actions, expected_results) if a.strip()]

        if title and pairs:
            steps_text = '\n'.join(action for action, _ in pairs)
            expected_text = '\n'.join(expected for _, expected in pairs)
            test = TestCase(title=title, precondition=precondition,
                            steps=steps_text, expected_result=expected_text,
                            project_id=project.id)
            db.session.add(test)
            db.session.flush()
            save_test_steps(test, [a for a, _ in pairs], [e for _, e in pairs])
            db.session.flush()
            saved_paths = []
            try:
                for index, step in enumerate(test.step_items):
                    saved_paths.extend(save_uploaded_screenshots(
                        request.files.getlist(f'test_step_screenshot_{index}[]'),
                        user_id=current_user.id, test_step_id=step.id
                    ))
                _save_inline_test_data_sets(test, request.form)
                create_test_version(test)
                db.session.commit()
            except ValueError as error:
                db.session.rollback()
                for path in saved_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception(
                            'Could not remove temporary screenshot after validation failure'
                        )
                flash(str(error), 'danger')
                return render_template('create_test.html', project_id=project.id)
            except Exception:
                db.session.rollback()
                for path in saved_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception(
                            'Could not remove temporary screenshot after failed test creation'
                        )
                raise
            flash('Тест добавлен!', 'success')
            return redirect(url_for('main.project_detail', project_id=project.id))
        flash('Заполните заголовок и добавьте хотя бы один шаг', 'danger')

    return render_template('create_test.html', project_id=project.id)


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_test(project_id, test_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    steps = ensure_test_steps(test)
    ensure_test_version(test)

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        actions = request.form.getlist('step_action[]')
        expected_results = request.form.getlist('step_expected[]')
        submitted_step_ids = request.form.getlist('step_id[]')
        if len(submitted_step_ids) != len(actions) or len(expected_results) != len(actions):
            flash('Некорректный список шагов. Обновите страницу и попробуйте снова.', 'danger')
            return redirect(url_for('main.edit_test', project_id=project.id, test_id=test.id))

        old_steps = TestStep.query.filter_by(test_case_id=test.id).order_by(TestStep.position).all()
        old_ids = {step.id for step in old_steps}
        pairs = []
        for action, expected, raw_step_id in zip(actions, expected_results, submitted_step_ids):
            action, expected = action.strip(), expected.strip()
            raw_step_id = raw_step_id.strip()
            if raw_step_id:
                try:
                    source_id = int(raw_step_id)
                except ValueError:
                    flash('Некорректный идентификатор шага.', 'danger')
                    return redirect(url_for('main.edit_test', project_id=project.id, test_id=test.id))
                if source_id not in old_ids:
                    flash('Список шагов устарел. Обновите страницу и попробуйте снова.', 'danger')
                    return redirect(url_for('main.edit_test', project_id=project.id, test_id=test.id))
            else:
                source_id = None
            if action:
                pairs.append((action, expected, source_id))

        submitted_existing_ids = [source_id for _, _, source_id in pairs if source_id is not None]
        if len(submitted_existing_ids) != len(set(submitted_existing_ids)):
            flash('Один и тот же существующий шаг указан несколько раз. Обновите страницу и попробуйте снова.', 'danger')
            return redirect(url_for('main.edit_test', project_id=project.id, test_id=test.id))

        if not title or not pairs:
            flash('Заголовок и хотя бы один шаг обязательны', 'danger')
        else:
            test.title = title
            test.precondition = request.form.get('precondition', '').strip()
            test.steps = '\n'.join(action for action, _, _ in pairs)
            test.expected_result = '\n'.join(expected for _, expected, _ in pairs)
            old_screenshots_by_id = {
                step.id: [
                    {
                        'stored_name': screenshot.stored_name,
                        'original_name': screenshot.original_name,
                        'mime_type': screenshot.mime_type,
                        'size_bytes': screenshot.size_bytes,
                        'created_at': screenshot.created_at,
                    }
                    for screenshot in step.screenshots
                ]
                for step in old_steps
            }
            old_screenshot_paths_to_remove = []
            save_test_steps(
                test, [a for a, _, _ in pairs], [e for _, e, _ in pairs],
                source_step_ids=[source_id for _, _, source_id in pairs]
            )
            db.session.flush()
            saved_paths = []
            try:
                upload_dir = Path(current_app.instance_path) / 'step-screenshots'
                retained_source_ids = {source_id for _, _, source_id in pairs if source_id is not None}
                for index, step in enumerate(test.step_items):
                    source_id = pairs[index][2]
                    uploads = [item for item in request.files.getlist(f'test_step_screenshot_{index}[]')
                               if item and item.filename]
                    old_items = old_screenshots_by_id.get(source_id, [])
                    if uploads:
                        old_screenshot_paths_to_remove.extend(upload_dir / item['stored_name'] for item in old_items)
                        saved_paths.extend(save_uploaded_screenshots(
                            uploads, user_id=current_user.id, test_step_id=step.id
                        ))
                    else:
                        # Сохраняем вложения именно исходного шага, даже если шаги переставили местами.
                        for item in old_items:
                            old_path = upload_dir / item['stored_name']
                            if not old_path.is_file():
                                continue
                            extension = old_path.suffix.lstrip('.') or 'img'
                            new_name = secrets.token_hex(24) + '.' + extension
                            new_path = upload_dir / new_name
                            new_path.write_bytes(old_path.read_bytes())
                            saved_paths.append(new_path)
                            db.session.add(TestStepScreenshot(
                                test_step_id=step.id,
                                user_id=current_user.id,
                                stored_name=new_name,
                                original_name=item['original_name'],
                                mime_type=item['mime_type'],
                                size_bytes=item['size_bytes'],
                                created_at=item['created_at'],
                            ))
                            old_screenshot_paths_to_remove.append(old_path)
                # Вложения шагов, удалённых из формы, удаляем только после успешного commit.
                for old_id, items in old_screenshots_by_id.items():
                    if old_id not in retained_source_ids:
                        old_screenshot_paths_to_remove.extend(upload_dir / item['stored_name'] for item in items)
                if 'data_set_count' in request.form:
                    _update_inline_test_data_sets(test, request.form)
                create_test_version(test)
                db.session.commit()
                for old_path in old_screenshot_paths_to_remove:
                    try:
                        old_path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception(
                            'Could not remove replaced screenshot after test case update'
                        )
            except ValueError as error:
                db.session.rollback()
                for path in saved_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception(
                            'Could not remove temporary screenshot after validation failure'
                        )
                flash(str(error), 'danger')
                return redirect(url_for('main.edit_test', project_id=project.id, test_id=test.id))
            except Exception:
                db.session.rollback()
                for path in saved_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception(
                            'Could not remove temporary screenshot after failed test case update'
                        )
                raise
            flash('Тест-кейс обновлён! Создана новая версия.', 'success')
            return redirect(url_for('main.test_detail', project_id=project.id, test_id=test.id))

    data_sets = TestDataSet.query.filter_by(test_case_id=test.id).order_by(
        TestDataSet.created_at.asc()
    ).all()
    inline_dataset = data_sets[0] if len(data_sets) == 1 else None
    inline_rows = list(inline_dataset.rows) if inline_dataset is not None else []
    inline_batches = (
        TestDataBatch.query.filter_by(dataset_id=inline_dataset.id).count()
        if inline_dataset is not None else 0
    )
    simple_inline_data = (
        len(data_sets) == 0 or
        (
            inline_dataset is not None
            and inline_dataset.is_default
            and len(inline_rows) <= 1
            and inline_batches == 0
            and (
                not inline_rows
                or (inline_rows[0].is_default and inline_rows[0].is_enabled)
            )
        )
    )
    inline_row = inline_rows[0] if inline_rows else None
    return render_template(
        'edit_test.html', project=project, test=test, steps=steps,
        data_sets=data_sets, simple_inline_data=simple_inline_data,
        inline_dataset=inline_dataset, inline_row=inline_row
    )


@main_bp.route('/project/<int:project_id>/test/<int:test_id>/delete', methods=['POST'])
@login_required
def delete_test(project_id, test_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()

    # Collect related IDs and filenames before bulk-deleting rows. Bulk deletes
    # bypass SQLAlchemy ORM cascades, so screenshot records need explicit cleanup.
    step_ids = [
        step_id for (step_id,) in db.session.query(TestStep.id)
        .filter_by(test_case_id=test.id).all()
    ]
    run_ids = [
        run_id for (run_id,) in db.session.query(TestRun.id)
        .filter_by(test_case_id=test.id).all()
    ]
    step_run_ids = []
    if run_ids:
        step_run_ids = [
            step_run_id for (step_run_id,) in db.session.query(StepRun.id)
            .filter(StepRun.test_run_id.in_(run_ids)).all()
        ]

    screenshot_names = []
    if step_ids:
        screenshot_names.extend(
            name for (name,) in db.session.query(TestStepScreenshot.stored_name)
            .filter(TestStepScreenshot.test_step_id.in_(step_ids)).all()
        )
        TestStepScreenshot.query.filter(
            TestStepScreenshot.test_step_id.in_(step_ids)
        ).delete(synchronize_session=False)

    if step_run_ids:
        screenshot_names.extend(
            name for (name,) in db.session.query(StepRunScreenshot.stored_name)
            .filter(StepRunScreenshot.step_run_id.in_(step_run_ids)).all()
        )
        StepRunScreenshot.query.filter(
            StepRunScreenshot.step_run_id.in_(step_run_ids)
        ).delete(synchronize_session=False)
        StepRun.query.filter(StepRun.id.in_(step_run_ids)).delete(synchronize_session=False)

    if run_ids:
        # Bulk deletion skips the TestRun.data_snapshot ORM cascade.
        TestRunDataSnapshot.query.filter(
            TestRunDataSnapshot.test_run_id.in_(run_ids)
        ).delete(synchronize_session=False)
        TestRun.query.filter(TestRun.id.in_(run_ids)).delete(synchronize_session=False)
    if step_ids:
        TestStep.query.filter(TestStep.id.in_(step_ids)).delete(synchronize_session=False)
    TestCaseVersion.query.filter_by(test_case_id=test.id).delete(synchronize_session=False)
    db.session.delete(test)
    db.session.commit()

    # Delete physical files only after the database transaction succeeds.
    upload_dir = Path(current_app.instance_path) / 'step-screenshots'
    for stored_name in set(screenshot_names):
        if not stored_name or Path(stored_name).name != stored_name:
            current_app.logger.warning('Skipping invalid screenshot filename during test deletion')
            continue
        try:
            (upload_dir / stored_name).unlink(missing_ok=True)
        except OSError:
            current_app.logger.exception(
                'Could not remove screenshot file after test case deletion'
            )

    flash('Тест-кейс удалён вместе с его результатами.', 'success')
    return redirect(url_for('main.project_detail', project_id=project.id))


@main_bp.route(
    '/project/<int:project_id>/test/<int:test_id>/data/<int:dataset_id>/rows/<int:row_id>/secrets/<int:column_id>',
    methods=['POST']
)
@login_required
def reveal_run_secret(project_id, test_id, dataset_id, row_id, column_id):
    """Reveal one secret only after an explicit, authenticated user action."""
    try:
        validate_csrf(request.headers.get('X-CSRFToken', ''))
    except ValidationError:
        abort(400, description='Недействительный CSRF-токен')
    project = Project.query.filter_by(id=project_id, user_id=current_user.id).first_or_404()
    test = TestCase.query.filter_by(id=test_id, project_id=project.id).first_or_404()
    dataset = TestDataSet.query.filter_by(id=dataset_id, test_case_id=test.id).first_or_404()
    row = TestDataRow.query.filter_by(id=row_id, dataset_id=dataset.id).first_or_404()
    column = TestDataColumn.query.filter_by(
        id=column_id, dataset_id=dataset.id, is_secret=True
    ).first_or_404()

    try:
        values = decrypt_secret_values(row.encrypted_values_json)
    except ValueError:
        current_app.logger.warning(
            'Secret reveal unavailable for user_id=%s project_id=%s dataset_id=%s column_id=%s',
            current_user.id, project.id, dataset.id, column.id,
        )
        return jsonify({'error': 'Секретное значение временно недоступно.'}), 503

    if column.key not in values:
        return jsonify({'error': 'Секретное значение не найдено.'}), 404

    response = jsonify({'value': values[column.key]})
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Vary'] = 'Cookie'
    return response


@main_bp.route('/project/<int:project_id>/run', methods=['GET', 'POST'])
@login_required
def run_tests(project_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))

    selected_test_id = request.args.get('test_id', type=int)
    data_set_id = request.args.get('data_set_id', type=int)
    data_row_id = request.args.get('data_row_id', type=int)
    batch_token = (request.args.get('batch_id') or '').strip()
    data_index = request.args.get('data_index', type=int)
    data_batch = None

    # Start a sequential run by freezing the active row IDs in a server-side record.
    if request.args.get('run_all') == '1' and not batch_token:
        if not selected_test_id or not data_set_id:
            flash('Выберите тест-кейс и набор данных для последовательного запуска.', 'danger')
            return redirect(url_for('main.project_detail', project_id=project.id))
        batch_test = TestCase.query.filter_by(
            id=selected_test_id, project_id=project.id
        ).first_or_404()
        batch_dataset = TestDataSet.query.filter_by(
            id=data_set_id, test_case_id=batch_test.id
        ).first_or_404()
        active_row_ids = [
            row.id for row in TestDataRow.query.filter_by(
                dataset_id=batch_dataset.id, is_enabled=True
            ).order_by(TestDataRow.position, TestDataRow.id).all()
        ]
        if not active_row_ids:
            flash('В наборе нет активных строк для запуска.', 'warning')
            return redirect(url_for('main.test_data_sets', project_id=project.id, test_id=batch_test.id))
        data_batch = TestDataBatch(
            token=secrets.token_urlsafe(24),
            user_id=current_user.id,
            test_case_id=batch_test.id,
            dataset_id=batch_dataset.id,
            row_ids_json=active_row_ids,
            next_index=0,
        )
        db.session.add(data_batch)
        db.session.commit()
        return redirect(url_for(
            'main.run_tests', project_id=project.id, test_id=batch_test.id,
            data_set_id=batch_dataset.id, run_all=1,
            batch_id=data_batch.token, data_index=0
        ))

    if batch_token:
        if not selected_test_id:
            abort(404)
        data_batch = TestDataBatch.query.filter_by(
            token=batch_token, user_id=current_user.id,
            test_case_id=selected_test_id
        ).first_or_404()
        if data_set_id and data_set_id != data_batch.dataset_id:
            abort(404)
        data_set_id = data_batch.dataset_id
        if data_index is None:
            data_index = data_batch.next_index
        if data_index != data_batch.next_index:
            return redirect(url_for(
                'main.run_tests', project_id=project.id, test_id=selected_test_id,
                data_set_id=data_set_id, run_all=1,
                batch_id=data_batch.token, data_index=data_batch.next_index
            ))
        batch_row_ids = data_batch.row_ids_json or []
        if data_index < 0 or data_index >= len(batch_row_ids):
            db.session.delete(data_batch)
            db.session.commit()
            flash('Последовательный запуск завершён.', 'success')
            return redirect(url_for('main.run_stats', project_id=project.id))
        data_row_id = batch_row_ids[data_index]

    if selected_test_id:
        selected_test = TestCase.query.filter_by(
            id=selected_test_id, project_id=project.id
        ).first_or_404()
        # If the user marked a data set as default while creating the test,
        # apply its default row when they start this test directly.
        if not data_set_id and not data_row_id:
            default_dataset = TestDataSet.query.filter_by(
                test_case_id=selected_test.id, is_default=True
            ).order_by(TestDataSet.id.asc()).first()
            if default_dataset:
                default_row = TestDataRow.query.filter_by(
                    dataset_id=default_dataset.id, is_enabled=True
                ).order_by(
                    TestDataRow.is_default.desc(),
                    TestDataRow.position.asc(),
                    TestDataRow.id.asc()
                ).first()
                if default_row is None:
                    flash(
                        'Для основного набора ещё не добавлена активная строка тестовых данных.',
                        'warning'
                    )
                    return redirect(url_for(
                        'main.test_data_sets',
                        project_id=project.id,
                        test_id=selected_test.id
                    ))
                data_set_id = default_dataset.id
                data_row_id = default_row.id
        tests = [selected_test]
        single_test = True
    else:
        tests = TestCase.query.filter_by(project_id=project.id).all()
        single_test = False

    if bool(data_set_id) != bool(data_row_id) or ((data_set_id or data_row_id) and not selected_test_id):
        flash('Для запуска с тестовыми данными выберите тест-кейс, набор и строку.', 'danger')
        return redirect(url_for('main.project_detail', project_id=project.id))

    if not tests:
        flash('В этом проекте нет тестов для прогона', 'warning')
        return redirect(url_for('main.project_detail', project_id=project.id))

    current_index = request.args.get('index', 0, type=int)
    current_index = max(0, min(current_index, len(tests) - 1))
    test = tests[current_index]
    steps = ensure_test_steps(test)
    dataset = None
    data_row = None
    prepared_data = None
    secret_fields = []
    display_precondition = test.precondition or ''
    display_steps = [
        {'action': step.action, 'expected_result': step.expected_result or ''}
        for step in steps
    ]
    if data_set_id and data_row_id:
        dataset = TestDataSet.query.filter_by(
            id=data_set_id, test_case_id=test.id
        ).first_or_404()
        data_row = TestDataRow.query.filter_by(
            id=data_row_id, dataset_id=dataset.id
        ).first()
        if data_row is None and data_batch:
            # A row can be deleted in another tab after the batch was created.
            # Stop cleanly instead of returning a 404 and leaving a stale batch.
            db.session.delete(data_batch)
            db.session.commit()
            flash(
                'Последовательный запуск остановлен: одна из строк тестовых данных была удалена.',
                'warning'
            )
            return redirect(url_for(
                'main.test_data_sets', project_id=project.id, test_id=test.id
            ))
        if data_row is None:
            abort(404)
        if not data_row.is_enabled and not data_batch:
            flash('Эта строка тестовых данных отключена.', 'warning')
            return redirect(url_for('main.test_data_sets', project_id=project.id, test_id=test.id))
        try:
            prepared_data = prepare_test_data(test, dataset, data_row)
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(url_for('main.test_data_sets', project_id=project.id, test_id=test.id))
        # Decrypted secrets are used server-side for substitution and snapshots,
        # but are never rendered into the initial HTML response.
        display_precondition = redact_secrets(
            prepared_data['precondition'], prepared_data
        )
        display_steps = prepared_data['redacted_steps']
        secret_fields = [
            {
                'label': column.label,
                'key': column.key,
                'column_id': column.id,
                'reveal_url': url_for(
                    'main.reveal_run_secret',
                    project_id=project.id,
                    test_id=test.id,
                    dataset_id=dataset.id,
                    row_id=data_row.id,
                    column_id=column.id,
                ),
            }
            for column in dataset.columns if column.is_secret
        ]

    if request.method == 'POST':
        statuses = request.form.getlist('step_status[]')
        comments = request.form.getlist('step_comment[]')

        if len(statuses) != len(steps) or len(comments) != len(steps):
            flash('Укажите статус и комментарий для каждого шага', 'danger')
        elif any(status not in STATUS_LABELS for status in statuses):
            flash('Некорректный статус шага', 'danger')
        else:
            if data_batch:
                # Claim this iteration atomically. Replayed requests cannot create duplicate runs.
                try:
                    claimed = TestDataBatch.query.filter_by(
                        id=data_batch.id,
                        user_id=current_user.id,
                        next_index=data_index,
                    ).update(
                        {TestDataBatch.next_index: data_index + 1},
                        synchronize_session=False,
                    )
                except OperationalError as error:
                    db.session.rollback()
                    message = str(getattr(error, 'orig', error)).lower()
                    if 'database is locked' not in message and 'database is busy' not in message:
                        raise
                    current_batch = TestDataBatch.query.filter_by(
                        token=batch_token, user_id=current_user.id,
                        test_case_id=test.id,
                    ).first()
                    if current_batch:
                        flash(
                            'База данных занята другим запросом. Повторите сохранение: '
                            'текущая итерация ещё не подтверждена.',
                            'warning'
                        )
                        return redirect(url_for(
                            'main.run_tests', project_id=project.id,
                            test_id=test.id, data_set_id=current_batch.dataset_id,
                            run_all=1, batch_id=current_batch.token,
                            data_index=current_batch.next_index,
                        ))
                    flash('Последовательный запуск уже завершён.', 'warning')
                    return redirect(url_for('main.run_stats', project_id=project.id))
                if claimed != 1:
                    db.session.rollback()
                    current_batch = TestDataBatch.query.filter_by(
                        token=batch_token, user_id=current_user.id,
                        test_case_id=test.id,
                    ).first()
                    if current_batch:
                        flash(
                            'Эта итерация уже была сохранена. Продолжите со следующей.',
                            'warning'
                        )
                        return redirect(url_for(
                            'main.run_tests', project_id=project.id,
                            test_id=test.id, data_set_id=current_batch.dataset_id,
                            run_all=1, batch_id=current_batch.token,
                            data_index=current_batch.next_index,
                        ))
                    flash('Последовательный запуск уже завершён.', 'warning')
                    return redirect(url_for('main.run_stats', project_id=project.id))

                # Keep the ORM object in sync with the atomic SQL update.
                data_batch.next_index = data_index + 1

            # Pin each run to the exact test-case snapshot that was current when it started.
            version = ensure_test_version(test)
            overall_status = step_status_summary([
                type('StepStatus', (), {'status': status})() for status in statuses
            ])
            run = TestRun(
                status=overall_status,
                test_case_id=test.id,
                version_id=version.id,
                user_id=current_user.id,
                comment=''
            )
            db.session.add(run)
            db.session.flush()
            if prepared_data:
                db.session.add(TestRunDataSnapshot(
                    test_run_id=run.id,
                    dataset_id=dataset.id,
                    data_row_id=data_row.id,
                    dataset_name_snapshot=prepared_data['dataset_name_snapshot'],
                    row_name_snapshot=prepared_data['row_name_snapshot'],
                    values_snapshot_json=prepared_data['values_snapshot'],
                    encrypted_values_snapshot=prepared_data['encrypted_values_snapshot'],
                    snapshot_version=1,
                ))
            uploaded_paths = []
            try:
                for index, (step, status, comment) in enumerate(zip(steps, statuses, comments)):
                    rendered_step = display_steps[index]
                    step_run = StepRun(
                        test_run_id=run.id,
                        test_step_id=step.id,
                        status=status,
                        comment=(redact_secrets(comment.strip(), prepared_data) if prepared_data else comment.strip()),
                        step_text=(prepared_data['redacted_steps'][index]['action'] if prepared_data else rendered_step['action']),
                        expected_result=(prepared_data['redacted_steps'][index]['expected_result'] if prepared_data else (rendered_step['expected_result'] or ''))
                    )
                    db.session.add(step_run)
                    db.session.flush()

                    uploads = request.files.getlist(f'step_screenshot_{index}[]')
                    uploads = [item for item in uploads if item and item.filename]
                    if len(uploads) > 5:
                        raise ValueError(f'Для шага {index + 1} можно прикрепить не более 5 изображений.')

                    demo_mode = current_app.config.get('DEMO_MODE', False)
                    max_screenshot_bytes = 2 * 1024 * 1024 if demo_mode else 5 * 1024 * 1024
                    for upload in uploads:
                        data = upload.read(max_screenshot_bytes + 1)
                        if not data:
                            continue
                        if len(data) > max_screenshot_bytes:
                            limit_mb = max_screenshot_bytes // (1024 * 1024)
                            raise ValueError(f'Размер одного изображения не должен превышать {limit_mb} МБ.')
                        if data.startswith(b'\xff\xd8\xff'):
                            image_type = 'jpeg'
                        elif data.startswith(b'\x89PNG\r\n\x1a\n'):
                            image_type = 'png'
                        elif data.startswith((b'GIF87a', b'GIF89a')):
                            image_type = 'gif'
                        else:
                            image_type = None
                        mime_types = {'jpeg': 'image/jpeg', 'png': 'image/png', 'gif': 'image/gif'}
                        if image_type not in mime_types:
                            # WEBP: RIFF....WEBP signature.
                            if not (len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP'):
                                raise ValueError('Разрешены только изображения PNG, JPEG, GIF и WEBP.')
                            mime_type = 'image/webp'
                            extension = 'webp'
                        else:
                            mime_type = mime_types[image_type]
                            extension = 'jpg' if image_type == 'jpeg' else image_type

                        stored_name = secrets.token_hex(24) + '.' + extension
                        upload_dir = Path(current_app.instance_path) / 'step-screenshots'
                        upload_dir.mkdir(parents=True, exist_ok=True)
                        file_path = upload_dir / stored_name
                        file_path.write_bytes(data)
                        uploaded_paths.append(file_path)

                        original_name = secure_filename(upload.filename or '')[:255] or f'screenshot.{extension}'
                        db.session.add(StepRunScreenshot(
                            step_run_id=step_run.id,
                            user_id=current_user.id,
                            stored_name=stored_name,
                            original_name=original_name,
                            mime_type=mime_type,
                            size_bytes=len(data)
                        ))

                db.session.commit()
            except ValueError as error:
                db.session.rollback()
                for file_path in uploaded_paths:
                    try:
                        file_path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception('Could not remove a temporary screenshot after validation failure')
                flash(str(error), 'danger')
                return redirect(url_for('main.run_tests', project_id=project.id,
                                        test_id=(test.id if single_test else None), index=current_index,
                                        data_set_id=data_set_id, data_row_id=data_row_id,
                                        run_all=(1 if data_batch else None),
                                        batch_id=(data_batch.token if data_batch else None),
                                        data_index=(data_index if data_batch else None)))
            except Exception:
                db.session.rollback()
                for file_path in uploaded_paths:
                    try:
                        file_path.unlink(missing_ok=True)
                    except OSError:
                        current_app.logger.exception('Could not remove a screenshot after a failed test-run save')
                raise

            if data_batch:
                completed_iterations = data_batch.next_index
                total_iterations = len(data_batch.row_ids_json or [])
                if data_batch.next_index < total_iterations:
                    return redirect(url_for(
                        'main.run_tests', project_id=project.id, test_id=test.id,
                        data_set_id=data_set_id, run_all=1,
                        batch_id=data_batch.token, data_index=data_batch.next_index
                    ))
                db.session.delete(data_batch)
                db.session.commit()
                flash(f'Последовательный запуск завершён: {completed_iterations} итераций.', 'success')
                return redirect(url_for('main.run_stats', project_id=project.id))

            next_index = current_index + 1
            if next_index < len(tests):
                if single_test:
                    return redirect(url_for('main.run_tests', project_id=project.id,
                                            test_id=test.id, index=next_index))
                return redirect(url_for('main.run_tests', project_id=project.id, index=next_index))
            return redirect(url_for('main.run_stats', project_id=project.id))

    return render_template(
        'run.html', project=project, test=test, steps=steps,
        display_steps=display_steps, display_precondition=display_precondition,
        dataset=dataset, data_row=data_row, data_batch=data_batch, data_index=data_index,
        secret_fields=secret_fields,
        current_index=current_index, total=len(tests),
        single_test=single_test, status_labels=STATUS_LABELS
    )


@main_bp.route('/test-step-screenshots/<int:screenshot_id>')
@login_required
def view_test_step_screenshot(screenshot_id):
    screenshot = TestStepScreenshot.query.filter_by(
        id=screenshot_id, user_id=current_user.id
    ).first_or_404()
    step = TestStep.query.get_or_404(screenshot.test_step_id)
    test = TestCase.query.get_or_404(step.test_case_id)
    project = Project.query.get_or_404(test.project_id)
    if project.user_id != current_user.id:
        abort(404)
    file_path = Path(current_app.instance_path) / 'step-screenshots' / screenshot.stored_name
    if not file_path.is_file():
        abort(404)
    return send_file(file_path, mimetype=screenshot.mime_type, as_attachment=False,
                     download_name=screenshot.original_name, max_age=0)


@main_bp.route('/screenshots/<int:screenshot_id>')
@login_required
def view_step_screenshot(screenshot_id):
    screenshot = StepRunScreenshot.query.filter_by(
        id=screenshot_id, user_id=current_user.id
    ).first_or_404()
    upload_dir = Path(current_app.instance_path) / 'step-screenshots'
    file_path = upload_dir / screenshot.stored_name
    if not file_path.is_file():
        abort(404)
    return send_file(file_path, mimetype=screenshot.mime_type, as_attachment=False,
                     download_name=screenshot.original_name, max_age=0)


@main_bp.route('/project/<int:project_id>/stats')
@login_required
def run_stats(project_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    runs = TestRun.query.join(TestCase).filter(
        TestCase.project_id == project.id,
        TestRun.user_id == current_user.id
    ).order_by(TestRun.timestamp.desc()).all()
    stats = {
        'PASS': sum(1 for r in runs if r.status == 'PASS'),
        'FAIL': sum(1 for r in runs if r.status == 'FAIL'),
        'SKIP': sum(1 for r in runs if r.status == 'SKIP'),
        'TOTAL': len(runs)
    }
    return render_template('stats.html', project=project, runs=runs, stats=stats,
                           status_labels=STATUS_LABELS)


@main_bp.route('/project/<int:project_id>/history')
@login_required
def run_history(project_id):
    project = user_project(project_id)
    if not project:
        return redirect(url_for('main.projects'))
    runs = TestRun.query.join(TestCase).filter(
        TestCase.project_id == project.id,
        TestRun.user_id == current_user.id
    ).order_by(TestRun.timestamp.desc()).all()
    for run in runs:
        run.step_runs = sorted(run.step_runs, key=lambda item: item.id)
    return render_template('history.html', project=project, runs=runs,
                           status_labels=STATUS_LABELS)


@main_bp.route('/project/<int:project_id>/export_pdf')
@login_required
def export_pdf(project_id):
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.enums import TA_LEFT
    from xml.sax.saxutils import escape
    from io import BytesIO
    import os

    project = user_project(project_id)
    if project is None:
        return redirect(url_for('main.projects'))

    from_date = request.args.get('from_date', '').strip()
    to_date = request.args.get('to_date', '').strip()

    runs_query = TestRun.query.join(TestCase).filter(
        TestCase.project_id == project.id,
        TestRun.user_id == current_user.id
    )
    if from_date:
        runs_query = runs_query.filter(TestRun.timestamp >= from_date)
    if to_date:
        runs_query = runs_query.filter(TestRun.timestamp <= to_date + ' 23:59:59')
    runs = runs_query.order_by(TestRun.timestamp.desc()).all()

    if not runs:
        flash('Нет результатов для экспорта за выбранный период', 'warning')
        return redirect(url_for('main.project_detail', project_id=project.id))

    # Поиск и регистрация шрифта с поддержкой кириллицы (Windows + Linux)
    font_candidates = [
        'C:/Windows/Fonts/arial.ttf',
        '/mnt/c/Windows/Fonts/arial.ttf',
        '/usr/share/fonts/truetype/msttcorefonts/Arial.ttf',
        '/usr/share/fonts/truetype/msttcorefonts/arial.ttf',
        '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    ]

    font_name = 'Helvetica'
    for font_path in font_candidates:
        if os.path.exists(font_path):
            try:
                pdfmetrics.registerFont(TTFont('CyrillicFont', font_path))
                font_name = 'CyrillicFont'
                break
            except Exception:
                continue

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4,
                            rightMargin=72, leftMargin=72,
                            topMargin=72, bottomMargin=72)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('CustomTitle', parent=styles['Title'], fontName=font_name)
    heading_style = ParagraphStyle('CustomHeading', parent=styles['Heading2'], fontName=font_name)
    normal_style = ParagraphStyle('CustomNormal', parent=styles['Normal'], fontName=font_name)
    cell_style = ParagraphStyle('Cell', parent=styles['Normal'], fontName=font_name,
                                fontSize=7, leading=9, alignment=TA_LEFT)

    elements = [Paragraph('Отчёт по проекту: ' + escape(project.name), title_style),
                Spacer(1, 0.25 * inch),
                Paragraph('Пользователь: ' + escape(current_user.email), normal_style),
                Paragraph('Дата: ' + datetime.now().strftime('%d.%m.%Y %H:%M'), normal_style)]

    if from_date or to_date:
        period_text = 'Период: ' + (from_date or '...') + ' — ' + (to_date or '...')
        elements.append(Paragraph(period_text, normal_style))

    elements.append(Spacer(1, 0.25 * inch))

    stats = {s: sum(1 for r in runs if r.status == s) for s in ['PASS', 'FAIL', 'SKIP']}
    elements.extend([Paragraph('Всего прогонов: ' + str(len(runs)), heading_style),
                     Paragraph('PASS: ' + str(stats['PASS']), normal_style),
                     Paragraph('FAIL: ' + str(stats['FAIL']), normal_style),
                     Paragraph('SKIP: ' + str(stats['SKIP']), normal_style),
                     Spacer(1, 0.25 * inch)])

    data = [[Paragraph('#', cell_style), Paragraph('Тест', cell_style),
             Paragraph('Версия', cell_style), Paragraph('Статус', cell_style),
             Paragraph('Комментарий', cell_style), Paragraph('Дата', cell_style)]]
    NL = chr(10)
    for idx, run in enumerate(runs, start=1):
        # Prefer the historical snapshot title; the live test case may have been renamed later.
        test_title = (
            run.version.title if run.version
            else (run.test_case.title if run.test_case else ('Тест #' + str(run.test_case_id)))
        )
        version_label = 'v' + str(run.version.version_number) if run.version else '—'
        comment = run.comment or ''
        run_data_snapshot = TestRunDataSnapshot.query.filter_by(
            test_run_id=run.id
        ).first()
        if run_data_snapshot:
            snapshot_label = (
                run_data_snapshot.dataset_name_snapshot + ' / '
                + run_data_snapshot.row_name_snapshot
            )
            comment = (comment + NL if comment else '') + 'Тестовые данные: ' + snapshot_label
        comment = escape(comment).replace(NL, '<br/>')
        data.append([
            Paragraph(str(idx), cell_style),
            Paragraph(escape(test_title).replace(NL, '<br/>'), cell_style),
            Paragraph(escape(version_label), cell_style),
            Paragraph(escape(STATUS_LABELS.get(run.status, run.status)), cell_style),
            Paragraph(comment, cell_style),
            Paragraph(run.timestamp.strftime('%d.%m.%Y %H:%M'), cell_style)
        ])

        if run.step_runs:
            data.append([Paragraph('', cell_style), Paragraph('<b>Шаги</b>', cell_style),
                         Paragraph('', cell_style), Paragraph('Статус', cell_style),
                         Paragraph('Комментарий', cell_style), Paragraph('Ожидаемый результат', cell_style)])
            for step_run in sorted(run.step_runs, key=lambda item: item.id):
                data.append([
                    Paragraph('', cell_style),
                    Paragraph(escape(step_run.step_text).replace(NL, '<br/>'), cell_style),
                    Paragraph('', cell_style),
                    Paragraph(escape(STATUS_LABELS.get(step_run.status, step_run.status)), cell_style),
                    Paragraph(escape(step_run.comment or '').replace(NL, '<br/>'), cell_style),
                    Paragraph(escape(step_run.expected_result or '').replace(NL, '<br/>'), cell_style)
                ])
                # В исторический PDF включаем только снимки, прикреплённые к этому прогону.
                # Скриншоты ожидаемого результата относятся к текущей версии тест-кейса
                # и не должны подменять вложения старого прогона.
                related_screenshots = list(step_run.screenshots)
                for screenshot in related_screenshots:
                    screenshot_path = Path(current_app.instance_path) / 'step-screenshots' / screenshot.stored_name
                    if os.path.isfile(screenshot_path):
                        try:
                            screenshot_image = Image(screenshot_path, width=1.25 * inch, height=0.9 * inch, kind='proportional')
                            data.append([
                                Paragraph('', cell_style),
                                Paragraph('Скриншот: ' + escape(screenshot.original_name), cell_style),
                                Paragraph('', cell_style),
                                Paragraph('', cell_style),
                                Paragraph(escape(step_run.comment or '').replace(NL, '<br/>'), cell_style),
                                screenshot_image
                            ])
                        except Exception:
                            current_app.logger.exception('Could not add screenshot %s to PDF', screenshot.id)

    table = Table(data, colWidths=[0.25*inch, 1.5*inch, 0.45*inch, 0.6*inch, 1.35*inch, 1.35*inch], repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('FONTNAME', (0, 0), (-1, -1), font_name),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)

    return send_file(buffer, as_attachment=True,
                     download_name=f'отчёт_{project.name}_{datetime.now().strftime("%Y%m%d_%H%M")}.pdf',
                     mimetype='application/pdf')
# ===== API-ТОКЕНЫ =====

@main_bp.route('/settings/api')
@login_required
def api_tokens():
    tokens = ApiToken.query.filter_by(user_id=current_user.id).order_by(ApiToken.created_at.desc()).all()
    return render_template('api_tokens.html', tokens=tokens)


@main_bp.route('/settings/api/create', methods=['POST'])
@login_required
def api_token_create():
    name = request.form.get('name', '').strip() or 'Без названия'
    token_value = secrets.token_urlsafe(48)
    token = ApiToken(
        user_id=current_user.id,
        token=token_value,
        name=name,
        allow_secret_data=(request.form.get('allow_secret_data') == '1')
    )
    db.session.add(token)
    db.session.commit()
    flash(f'Токен «{name}» создан. Скопируйте его — он больше не будет показан.', 'success')
    return redirect(url_for('main.api_tokens'))


@main_bp.route('/settings/api/<int:token_id>/secret-access', methods=['POST'])
@login_required
def api_token_secret_access(token_id):
    token = ApiToken.query.get_or_404(token_id)
    if token.user_id != current_user.id:
        flash('Доступ запрещён', 'danger')
        return redirect(url_for('main.api_tokens'))
    token.allow_secret_data = request.form.get('allow_secret_data') == '1'
    db.session.commit()
    flash('Разрешение на получение секретных данных обновлено.', 'success')
    return redirect(url_for('main.api_tokens'))


@main_bp.route('/settings/api/delete/<int:token_id>', methods=['POST'])
@login_required
def api_token_delete(token_id):
    token = ApiToken.query.get_or_404(token_id)
    if token.user_id != current_user.id:
        flash('Доступ запрещён', 'danger')
        return redirect(url_for('main.api_tokens'))
    db.session.delete(token)
    db.session.commit()
    flash('Токен удалён', 'success')
    return redirect(url_for('main.api_tokens'))
