import os
from datetime import datetime, timedelta
import pytz
import time
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_from_directory
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
import logging
from backup_service import BackupService
from models import db, User, Repository, BackupJob, PasswordResetCode, RELEASE_MODES, TOKEN_MODES, ACCENT_COLORS, DEFAULT_ACCENT
import atexit

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('/app/logs/app.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Set APScheduler logging level to WARNING to reduce noise
logging.getLogger('apscheduler').setLevel(logging.WARNING)

# Set timezone
LOCAL_TZ = pytz.timezone(os.environ.get('TZ', 'UTC'))

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:////app/data/github_backup.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Diagnostic logging for DB path
db_uri = app.config['SQLALCHEMY_DATABASE_URI']
logger.info(f"Configured DB URI: {db_uri}")
if db_uri.startswith('sqlite:///') or db_uri.startswith('sqlite:////'):
    # Normalize both relative and absolute sqlite URIs
    normalized = db_uri.replace('sqlite:////', '/').replace('sqlite:///', '')
    # If we replaced absolute variant, ensure leading slash retained
    if db_uri.startswith('sqlite:////'):
        sqlite_file = '/' + normalized.lstrip('/')
    else:
        sqlite_file = os.path.abspath(normalized)
    parent = os.path.dirname(sqlite_file)
    try:
        os.makedirs(parent, exist_ok=True)
        stat_parent = os.stat(parent)
        logger.info(f"SQLite file target: {sqlite_file} (parent exists, perms {oct(stat_parent.st_mode)[-3:]})")
    except Exception as e:
        logger.error(f"Failed ensuring SQLite directory {parent}: {e}")

# Initialize extensions
db.init_app(app)

# Configure local timezone detection
def get_local_timezone():
    """Detect the local system timezone"""
    # Try environment variable first (Docker/container support)
    tz_env = os.environ.get('TZ')
    if tz_env:
        try:
            return pytz.timezone(tz_env)
        except pytz.UnknownTimeZoneError:
            logger.warning(f"Unknown timezone in TZ environment variable: {tz_env}")
    
    # Try system timezone
    try:
        # Get system timezone
        local_tz_name = time.tzname[time.daylight] if time.daylight else time.tzname[0]
        if local_tz_name:
            # Try to map common abbreviations to full timezone names
            tz_mapping = {
                'CET': 'Europe/Amsterdam',
                'CEST': 'Europe/Amsterdam', 
                'EST': 'America/New_York',
                'EDT': 'America/New_York',
                'PST': 'America/Los_Angeles',
                'PDT': 'America/Los_Angeles',
                'UTC': 'UTC',
                'GMT': 'UTC'
            }
            
            full_tz_name = tz_mapping.get(local_tz_name, local_tz_name)
            return pytz.timezone(full_tz_name)
    except:
        pass
    
    # Fallback to UTC
    logger.warning("Could not detect local timezone, using UTC")
    return pytz.UTC

LOCAL_TZ = get_local_timezone()
logger.info(f"Using timezone: {LOCAL_TZ}")

def to_local_time(utc_dt):
    """Convert UTC datetime to local time"""
    if utc_dt is None:
        return None
    if utc_dt.tzinfo is None:
        # Assume UTC if no timezone info
        utc_dt = pytz.utc.localize(utc_dt)
    return utc_dt.astimezone(LOCAL_TZ)

# Add Jinja2 filters
@app.template_filter('local_time')
def local_time_filter(utc_dt):
    """Jinja2 filter to convert UTC time to local time"""
    return to_local_time(utc_dt)

@app.template_filter('format_local_time')
def format_local_time_filter(utc_dt, format_str='%Y-%m-%d %H:%M'):
    """Jinja2 filter to format UTC time as local time"""
    local_dt = to_local_time(utc_dt)
    if local_dt is None:
        return "Never"
    
    # Get timezone abbreviation
    tz_name = local_dt.strftime('%Z')
    if not tz_name:  # Fallback if %Z doesn't work
        tz_name = str(LOCAL_TZ).split('/')[-1] if '/' in str(LOCAL_TZ) else str(LOCAL_TZ)
    
    return f"{local_dt.strftime(format_str)} {tz_name}"

# Immediate connectivity test (runs once at startup)
from sqlalchemy import text
with app.app_context():
    try:
        db.session.execute(text('SELECT 1'))
        logger.info('Initial DB connectivity test succeeded.')
    except Exception as e:
        logger.error(f'Initial DB connectivity test failed: {e}')

@app.context_processor
def inject_accent_colors():
    accent = DEFAULT_ACCENT
    if current_user.is_authenticated and getattr(current_user, 'accent_color', None) in ACCENT_COLORS:
        accent = current_user.accent_color
    return {'accent_colors': ACCENT_COLORS, 'current_accent': accent}

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

# Initialize backup service
backup_service = BackupService()

# Initialize scheduler with job store to prevent duplicates
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.executors.pool import ThreadPoolExecutor

jobstores = {
    'default': MemoryJobStore()
}
executors = {
    'default': ThreadPoolExecutor(max_workers=2)  # Limit concurrent backups
}
job_defaults = {
    'coalesce': True,  # Combine multiple pending executions of the same job
    'max_instances': 1,  # Only one instance of a job can run at a time
    'misfire_grace_time': 60  # 1 minute grace time for missed jobs
}

scheduler = BackgroundScheduler(
    jobstores=jobstores,
    executors=executors,
    job_defaults=job_defaults,
    timezone=LOCAL_TZ
)
scheduler.start()
atexit.register(lambda: scheduler.shutdown())

def schedule_all_repositories():
    """Schedule all active repositories on startup"""
    from datetime import datetime, timedelta  # Import to ensure availability
    
    try:
        # Clean up any stuck 'running' jobs from previous sessions
        stuck_jobs = BackupJob.query.filter_by(status='running').all()
        if stuck_jobs:
            logger.warning(f"Found {len(stuck_jobs)} stuck 'running' jobs from previous session")
            for stuck_job in stuck_jobs:
                stuck_job.status = 'failed'
                stuck_job.error_message = 'Job was running when application restarted'
                stuck_job.completed_at = datetime.utcnow()
                logger.info(f"Marked stuck job as failed: {stuck_job.id} for repository {stuck_job.repository_id}")
            db.session.commit()
        
        # Auto-cleanup: Remove duplicate backup jobs created within last hour
        cutoff = datetime.utcnow() - timedelta(hours=1)
        recent_jobs = BackupJob.query.filter(BackupJob.created_at > cutoff).all()
        
        # Group by repository and find duplicates
        repo_jobs = {}
        for job in recent_jobs:
            repo_id = job.repository_id
            if repo_id not in repo_jobs:
                repo_jobs[repo_id] = []
            repo_jobs[repo_id].append(job)
        
        duplicates_cleaned = 0
        for repo_id, jobs in repo_jobs.items():
            if len(jobs) > 1:
                # Sort by creation time, keep the first one, mark others as failed
                jobs.sort(key=lambda j: j.created_at)
                for duplicate_job in jobs[1:]:
                    if duplicate_job.status in ['pending', 'running']:
                        duplicate_job.status = 'failed'
                        duplicate_job.error_message = 'Duplicate job automatically cleaned up'
                        duplicate_job.completed_at = datetime.utcnow()
                        duplicates_cleaned += 1
                        logger.info(f"Auto-cleaned duplicate job {duplicate_job.id} for repository {repo_id}")
        
        if duplicates_cleaned > 0:
            db.session.commit()
            logger.info(f"Auto-cleaned {duplicates_cleaned} duplicate backup jobs")

        # First, clear any existing jobs to prevent duplicates
        existing_jobs = scheduler.get_jobs()
        for job in existing_jobs:
            if job.id.startswith('backup_'):
                scheduler.remove_job(job.id)
                logger.info(f"Removed existing job on startup: {job.id}")
        
        # Clear our tracking as well
        with _job_tracking_lock:
            _scheduled_jobs.clear()
            logger.info("Cleared job tracking set")
        
        repositories = Repository.query.filter_by(is_active=True).all()
        scheduled_count = 0
        for repository in repositories:
            if repository.schedule_type != 'manual':
                schedule_backup_job(repository)
                scheduled_count += 1
                logger.info(f"Scheduled backup job for repository: {repository.name} ({repository.schedule_type})")
        logger.info(f"Scheduled {scheduled_count} backup jobs on startup")
        
        # Schedule a periodic health check job to monitor for duplicates
        def scheduler_health_check():
            from datetime import datetime, timedelta
            with app.app_context():
                try:
                    # Check for duplicate jobs in scheduler
                    all_jobs = scheduler.get_jobs()
                    backup_jobs = [job for job in all_jobs if job.id.startswith('backup_')]
                    job_ids = [job.id for job in backup_jobs]
                    
                    # Check for duplicate job IDs
                    if len(job_ids) != len(set(job_ids)):
                        logger.error("Duplicate scheduler job IDs detected! Cleaning up...")
                        # Remove all backup jobs and reschedule
                        for job in backup_jobs:
                            scheduler.remove_job(job.id)
                        
                        # Clear tracking and reschedule
                        with _job_tracking_lock:
                            _scheduled_jobs.clear()
                        
                        # Reschedule active repositories
                        repositories = Repository.query.filter_by(is_active=True).all()
                        for repo in repositories:
                            if repo.schedule_type != 'manual':
                                schedule_backup_job(repo)
                        
                        logger.info("Scheduler health check: cleaned up and rescheduled jobs")
                    
                    # Auto-cleanup old failed jobs (older than 7 days)
                    old_cutoff = datetime.utcnow() - timedelta(days=7)
                    old_jobs = BackupJob.query.filter(
                        BackupJob.status == 'failed',
                        BackupJob.created_at < old_cutoff
                    ).all()
                    
                    if old_jobs:
                        for old_job in old_jobs:
                            db.session.delete(old_job)
                        db.session.commit()
                        logger.info(f"Auto-cleaned {len(old_jobs)} old failed backup jobs")
                        
                except Exception as e:
                    logger.error(f"Scheduler health check failed: {e}")
        
        # Schedule health check to run every 6 hours
        scheduler.add_job(
            func=scheduler_health_check,
            trigger=CronTrigger(hour='*/6', timezone=LOCAL_TZ),
            id='scheduler_health_check',
            name='Scheduler Health Check',
            replace_existing=True,
            misfire_grace_time=300,
            coalesce=True,
            max_instances=1
        )
        logger.info("Scheduled periodic scheduler health check")
        
    except Exception as e:
        logger.error(f"Error scheduling repositories on startup: {e}")

# Thread-safe flag to ensure we only initialize once
import threading
_scheduler_lock = threading.Lock()
_scheduler_initialized = False

# Global tracking of scheduled jobs to prevent duplicates
_scheduled_jobs = set()
_job_tracking_lock = threading.Lock()

def ensure_scheduler_initialized():
    """Ensure scheduler is initialized with existing repositories (thread-safe)"""
    global _scheduler_initialized
    if _scheduler_initialized:
        return
        
    with _scheduler_lock:
        # Double-check pattern to avoid race conditions
        if not _scheduler_initialized:
            logger.info("Initializing scheduler with existing repositories...")
            schedule_all_repositories()
            _scheduler_initialized = True
            logger.info("Scheduler initialization completed")

def get_release_mode_from_form():
    """Read the release backup mode from the submitted form, defaulting to no releases"""
    release_mode = request.form.get('release_mode', 'none')
    return release_mode if release_mode in RELEASE_MODES else 'none'

def get_token_settings_from_form():
    """Read the token choice from the submitted form as (token_mode, custom_token, error)"""
    token_mode = request.form.get('token_mode', 'none')
    if token_mode not in TOKEN_MODES:
        token_mode = 'none'
    # A custom token is only kept while the repository actually uses it
    custom_token = request.form.get('github_token', '').strip() if token_mode == 'custom' else ''

    error = None
    if token_mode == 'custom' and not custom_token:
        error = 'Please enter a custom GitHub token or choose another token option'
    elif token_mode == 'global' and not current_user.github_token:
        error = 'No global GitHub token is saved yet. Add one in Settings first'
    return token_mode, custom_token, error

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

@app.route('/')
@login_required
def dashboard():
    repositories = Repository.query.filter_by(user_id=current_user.id).all()
    recent_jobs = BackupJob.query.filter_by(user_id=current_user.id).order_by(BackupJob.created_at.desc()).limit(10).all()
    return render_template('dashboard.html', repositories=repositories, recent_jobs=recent_jobs)

@app.route('/login', methods=['GET', 'POST'])
def login():
    # Auto-create default admin if no users
    if User.query.count() == 0:
        admin = User(username='admin', password_hash=generate_password_hash('changeme'), is_admin=True, theme='dark')
        db.session.add(admin)
        db.session.commit()
        logger.warning('Default admin user created with username=admin password=changeme; please change immediately.')
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        user = User.query.filter_by(username=username).first()
        
        if user and check_password_hash(user.password_hash, password):
            login_user(user)
            return redirect(url_for('dashboard'))
        else:
            flash('Invalid username or password', 'error')
    
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/settings', methods=['GET', 'POST'])
@login_required
def user_settings():
    if request.method == 'POST':
        # Handle theme change
        theme = request.form.get('theme')
        if theme in ['dark', 'light']:
            current_user.theme = theme
            accent = request.form.get('accent_color')
            if accent in ACCENT_COLORS:
                current_user.accent_color = accent
            flash('Appearance settings updated', 'success')
            db.session.commit()
            return redirect(url_for('user_settings'))
        
        # Handle global GitHub token
        token_action = request.form.get('token_action')
        if token_action == 'save':
            new_token = request.form.get('global_github_token', '').strip()
            if new_token:
                current_user.github_token = new_token
                db.session.commit()
                flash('Global GitHub token saved', 'success')
            else:
                flash('Please enter a GitHub token', 'error')
            return redirect(url_for('user_settings'))
        if token_action == 'remove':
            current_user.github_token = None
            db.session.commit()
            flash('Global GitHub token removed', 'success')
            return redirect(url_for('user_settings'))

        # Handle account changes
        new_username = request.form.get('username', '').strip()
        current_password = request.form.get('current_password', '')
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')

        # Change username
        if new_username and new_username != current_user.username:
            if User.query.filter_by(username=new_username).first():
                flash('Username already taken', 'error')
                return redirect(url_for('user_settings'))
            current_user.username = new_username
            flash('Username updated', 'success')

        # Change password
        if new_password:
            if not check_password_hash(current_user.password_hash, current_password):
                flash('Current password incorrect', 'error')
                return redirect(url_for('user_settings'))
            if new_password != confirm_password:
                flash('New passwords do not match', 'error')
                return redirect(url_for('user_settings'))
            current_user.password_hash = generate_password_hash(new_password)
            flash('Password updated', 'success')

        db.session.commit()
        return redirect(url_for('user_settings'))

    global_token_repos = Repository.query.filter_by(user_id=current_user.id, token_mode='global').count()
    return render_template('settings.html', global_token_repos=global_token_repos)

import secrets

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        user = User.query.filter_by(username=username).first()
        if not user:
            flash('If that user exists, a reset code has been generated (check logs).', 'info')
            return redirect(url_for('forgot_password'))
        # Invalidate previous unused codes for this user
        PasswordResetCode.query.filter_by(user_id=user.id, used=False).delete()
        code = secrets.token_hex(4)
        prc = PasswordResetCode(user_id=user.id, code=code)
        db.session.add(prc)
        db.session.commit()
        logger.warning(f'PASSWORD RESET CODE for user={user.username}: {code}')
        flash('Reset code generated. Check server logs.', 'info')
        return redirect(url_for('reset_password'))
    return render_template('forgot_password.html')

@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        code = request.form.get('code', '').strip()
        new_password = request.form.get('new_password', '')
        confirm_password = request.form.get('confirm_password', '')
        user = User.query.filter_by(username=username).first()
        if not user:
            flash('Invalid code or user', 'error')
            return redirect(url_for('reset_password'))
        prc = PasswordResetCode.query.filter_by(user_id=user.id, code=code, used=False).first()
        if not prc:
            flash('Invalid or already used code', 'error')
            return redirect(url_for('reset_password'))
        if new_password != confirm_password or not new_password:
            flash('Passwords do not match or empty', 'error')
            return redirect(url_for('reset_password'))
        user.password_hash = generate_password_hash(new_password)
        prc.used = True
        db.session.commit()
        flash('Password reset successful. You can now log in.', 'success')
        return redirect(url_for('login'))
    return render_template('reset_password.html')

@app.route('/repositories')
@login_required
def repositories():
    repos = Repository.query.filter_by(user_id=current_user.id).order_by(Repository.id).all()

    # Get backup job status
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    running_jobs = BackupJob.query.filter_by(user_id=current_user.id, status='running').all()
    pending_jobs = BackupJob.query.filter_by(user_id=current_user.id, status='pending').all()
    completed_jobs = BackupJob.query.filter(
        BackupJob.user_id == current_user.id,
        BackupJob.status == 'completed',
        BackupJob.completed_at >= today_start
    ).all()
    failed_jobs = BackupJob.query.filter_by(user_id=current_user.id, status='failed').all()
    
    # Calculate status
    total_repos = len(repos)
    running_count = len(running_jobs)
    pending_count = len(pending_jobs)
    
    # Status percentage (based on active backups vs total)
    active_backups = running_count + pending_count
    
    backup_status = {
        'running': running_count,
        'pending': pending_count,
        'completed': len(completed_jobs),
        'failed': len(failed_jobs),
        'total_repos': total_repos,
        'active': active_backups > 0,
        'running_jobs': running_jobs,
        'pending_jobs': pending_jobs
    }
    
    return render_template('repositories.html', repositories=repos, backup_status=backup_status)

@app.route('/repositories/add', methods=['GET', 'POST'])
@login_required
def add_repository():
    if request.method == 'POST':
        repo_url = request.form['repo_url']
        token_mode, github_token, token_error = get_token_settings_from_form()
        if token_error:
            flash(token_error, 'error')
            return render_template('add_repository.html')
        backup_format = request.form['backup_format']
        schedule_type = request.form['schedule_type']
        retention_count = int(request.form['retention_count'])
        
        # Handle custom schedule fields
        custom_interval = None
        custom_unit = None
        custom_hour = 2
        custom_minute = 0
        
        if schedule_type == 'custom':
            custom_interval = int(request.form.get('custom_interval', 1))
            custom_unit = request.form.get('custom_unit', 'days')
            custom_time = request.form.get('custom_time', '02:00')
            
            # Validate custom schedule parameters
            if custom_unit == 'days' and (custom_interval < 1 or custom_interval > 365):
                flash('Custom interval for days must be between 1 and 365', 'error')
                return render_template('add_repository.html')
            elif custom_unit == 'weeks' and (custom_interval < 1 or custom_interval > 52):
                flash('Custom interval for weeks must be between 1 and 52', 'error')
                return render_template('add_repository.html')
            elif custom_unit == 'months' and (custom_interval < 1 or custom_interval > 12):
                flash('Custom interval for months must be between 1 and 12', 'error')
                return render_template('add_repository.html')
            
            try:
                time_parts = custom_time.split(':')
                custom_hour = int(time_parts[0])
                custom_minute = int(time_parts[1])
                
                if custom_hour < 0 or custom_hour > 23:
                    flash('Hour must be between 0 and 23', 'error')
                    return render_template('add_repository.html')
                if custom_minute < 0 or custom_minute > 59:
                    flash('Minute must be between 0 and 59', 'error')
                    return render_template('add_repository.html')
                    
            except (IndexError, ValueError):
                flash('Invalid time format. Please use HH:MM format', 'error')
                return render_template('add_repository.html')
        
        # Extract repo name from URL
        repo_name = repo_url.split('/')[-1].replace('.git', '')
        
        repository = Repository(
            user_id=current_user.id,
            name=repo_name,
            url=repo_url,
            token_mode=token_mode,
            github_token=github_token,
            backup_format=backup_format,
            schedule_type=schedule_type,
            retention_count=retention_count,
            release_mode=get_release_mode_from_form(),
            custom_interval=custom_interval,
            custom_unit=custom_unit,
            custom_hour=custom_hour,
            custom_minute=custom_minute,
            is_active=True
        )
        
        db.session.add(repository)
        db.session.commit()
        
        # Schedule the backup job
        schedule_backup_job(repository)
        
        flash('Repository added successfully', 'success')
        return redirect(url_for('repositories'))
    
    return render_template('add_repository.html')

@app.route('/repositories/add-by-username', methods=['GET', 'POST'])
@login_required
def add_repositories_by_username():
    """Add all repositories from a GitHub user"""
    if request.method == 'POST':
        github_username = request.form.get('github_username', '').strip()
        token_mode, custom_token, token_error = get_token_settings_from_form()
        github_token = current_user.github_token if token_mode == 'global' else custom_token
        backup_format = request.form.get('backup_format', 'folder')
        schedule_type = request.form.get('schedule_type', 'daily')
        retention_count = int(request.form.get('retention_count', 5))
        release_mode = get_release_mode_from_form()

        if not github_username:
            flash('Please provide a GitHub username', 'error')
            return render_template('add_by_username.html')

        if token_error:
            flash(token_error, 'error')
            return render_template('add_by_username.html')
        
        try:
            from github import Github, GithubException
            
            # Initialize GitHub API
            if github_token:
                g = Github(github_token)
            else:
                g = Github()  # Unauthenticated (limited rate limit)
            
            # Fetch the user
            try:
                user = g.get_user(github_username)
            except GithubException as e:
                flash(f'GitHub user "{github_username}" not found or API error: {str(e)}', 'error')
                logger.warning(f"Failed to fetch GitHub user {github_username}: {str(e)}")
                return render_template('add_by_username.html')
            
            # Get all repositories
            try:
                repos = user.get_repos(type='all')  # all, public, private
                repos_list = list(repos)
            except GithubException as e:
                flash(f'Error fetching repositories: {str(e)}', 'error')
                logger.warning(f"Failed to fetch repos for {github_username}: {str(e)}")
                return render_template('add_by_username.html')
            
            if not repos_list:
                flash(f'No repositories found for user "{github_username}"', 'info')
                return redirect(url_for('repositories'))
            
            added_count = 0
            skipped_count = 0
            failed_repos = []
            
            for repo in repos_list:
                try:
                    # Skip if repo is a fork (optional - change if you want to include forks)
                    if repo.fork:
                        logger.info(f"Skipping forked repository: {repo.name}")
                        skipped_count += 1
                        continue
                    
                    repo_name = repo.name
                    repo_url = repo.clone_url  # Uses HTTPS URL
                    
                    # Check if this repository already exists for this user
                    existing = Repository.query.filter_by(
                        user_id=current_user.id,
                        name=repo_name,
                        url=repo_url
                    ).first()
                    
                    if existing:
                        logger.info(f"Repository {repo_name} already exists for user, skipping")
                        skipped_count += 1
                        continue
                    
                    # Only store a custom token on private repositories
                    repo_token_mode = token_mode
                    if token_mode == 'custom' and not repo.private:
                        repo_token_mode = 'none'

                    # Create new repository record
                    new_repo = Repository(
                        user_id=current_user.id,
                        name=repo_name,
                        url=repo_url,
                        token_mode=repo_token_mode,
                        github_token=custom_token if repo_token_mode == 'custom' else '',
                        backup_format=backup_format,
                        schedule_type=schedule_type,
                        retention_count=retention_count,
                        release_mode=release_mode,
                        is_active=True
                    )
                    
                    db.session.add(new_repo)
                    added_count += 1
                    logger.info(f"Added repository: {repo_name}")
                    
                except Exception as e:
                    failed_repos.append((repo.name, str(e)))
                    logger.error(f"Failed to add repository {repo.name}: {str(e)}")
                    continue
            
            # Commit all new repositories
            if added_count > 0:
                try:
                    db.session.commit()
                    logger.info(f"Committed {added_count} new repositories for user {current_user.id}")
                    
                    # Now schedule backup jobs for newly added repositories
                    new_repos = Repository.query.filter_by(
                        user_id=current_user.id,
                        name=repo_name  # This will get the last one, but we'll schedule all active ones
                    ).filter(Repository.schedule_type != 'manual').all()
                    
                    # Actually, let's schedule all added repos from this batch
                    # Get repos added in last few seconds
                    cutoff_time = datetime.utcnow() - timedelta(seconds=5)
                    recently_added = Repository.query.filter_by(
                        user_id=current_user.id,
                        is_active=True
                    ).filter(Repository.created_at > cutoff_time).all()
                    
                    for repo in recently_added:
                        if repo.schedule_type != 'manual':
                            try:
                                schedule_backup_job(repo)
                                logger.info(f"Scheduled backup for {repo.name}")
                            except Exception as e:
                                logger.error(f"Failed to schedule backup for {repo.name}: {e}")
                    
                except Exception as e:
                    db.session.rollback()
                    flash(f'Error saving repositories: {str(e)}', 'error')
                    logger.error(f"Failed to commit repositories: {str(e)}")
                    return render_template('add_by_username.html')
            
            # Build success message
            message = f'Successfully added {added_count} repositories'
            if skipped_count > 0:
                message += f' ({skipped_count} skipped - already exist or are forks)'
            if failed_repos:
                message += f' ({len(failed_repos)} failed)'
            
            flash(message, 'success')
            
            if failed_repos:
                logger.warning(f"Failed to add {len(failed_repos)} repositories: {failed_repos}")
            
            return redirect(url_for('repositories'))
            
        except Exception as e:
            flash(f'Unexpected error: {str(e)}', 'error')
            logger.error(f"Unexpected error in add_repositories_by_username: {str(e)}", exc_info=True)
            return render_template('add_by_username.html')
    
    return render_template('add_by_username.html')

@app.route('/repositories/<int:repo_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_repository(repo_id):
    repository = Repository.query.filter_by(id=repo_id, user_id=current_user.id).first_or_404()
    
    if request.method == 'POST':
        token_mode, github_token, token_error = get_token_settings_from_form()
        if token_error:
            flash(token_error, 'error')
            return render_template('edit_repository.html', repository=repository)
        repository.token_mode = token_mode
        repository.github_token = github_token
        repository.backup_format = request.form['backup_format']
        repository.schedule_type = request.form['schedule_type']
        repository.retention_count = int(request.form['retention_count'])
        repository.release_mode = get_release_mode_from_form()
        repository.is_active = 'is_active' in request.form
        
        # Handle custom schedule fields
        if repository.schedule_type == 'custom':
            custom_interval = int(request.form.get('custom_interval', 1))
            custom_unit = request.form.get('custom_unit', 'days')
            custom_time = request.form.get('custom_time', '02:00')
            
            # Validate custom schedule parameters
            if custom_unit == 'days' and (custom_interval < 1 or custom_interval > 365):
                flash('Custom interval for days must be between 1 and 365', 'error')
                return render_template('edit_repository.html', repository=repository)
            elif custom_unit == 'weeks' and (custom_interval < 1 or custom_interval > 52):
                flash('Custom interval for weeks must be between 1 and 52', 'error')
                return render_template('edit_repository.html', repository=repository)
            elif custom_unit == 'months' and (custom_interval < 1 or custom_interval > 12):
                flash('Custom interval for months must be between 1 and 12', 'error')
                return render_template('edit_repository.html', repository=repository)
            
            repository.custom_interval = custom_interval
            repository.custom_unit = custom_unit
            
            try:
                time_parts = custom_time.split(':')
                repository.custom_hour = int(time_parts[0])
                repository.custom_minute = int(time_parts[1])
                
                if repository.custom_hour < 0 or repository.custom_hour > 23:
                    flash('Hour must be between 0 and 23', 'error')
                    return render_template('edit_repository.html', repository=repository)
                if repository.custom_minute < 0 or repository.custom_minute > 59:
                    flash('Minute must be between 0 and 59', 'error')
                    return render_template('edit_repository.html', repository=repository)
                    
            except (IndexError, ValueError):
                flash('Invalid time format. Please use HH:MM format', 'error')
                return render_template('edit_repository.html', repository=repository)
        else:
            # Reset custom fields when not using custom schedule
            repository.custom_interval = None
            repository.custom_unit = None
            repository.custom_hour = 2
            repository.custom_minute = 0
        
        db.session.commit()
        
        # Reschedule the backup job - more robust approach
        job_id = f'backup_{repo_id}'
        try:
            # Remove job if it exists
            if scheduler.get_job(job_id):
                scheduler.remove_job(job_id)
                logger.info(f"Removed existing job during edit: {job_id}")
        except Exception as e:
            logger.warning(f"Could not remove job during edit {job_id}: {e}")
        
        # Wait a moment to ensure job removal is complete
        import time
        time.sleep(0.1)
        
        if repository.is_active and repository.schedule_type != 'manual':
            schedule_backup_job(repository)
            logger.info(f"Rescheduled job for repository: {repository.name}")
        
        flash('Repository updated successfully', 'success')
        return redirect(url_for('repositories'))
    
    return render_template('edit_repository.html', repository=repository)

@app.route('/repositories/<int:repo_id>/delete', methods=['POST'])
@login_required
def delete_repository(repo_id):
    repository = Repository.query.filter_by(id=repo_id, user_id=current_user.id).first_or_404()

    # Remove scheduled job
    try:
        scheduler.remove_job(f'backup_{repo_id}')
    except:
        pass

    # Remove backup files and folder from disk
    try:
        backup_service.delete_repository_backups(repository)
    except Exception as e:
        logger.error(f"Failed to delete backup files for repository {repository.id}: {str(e)}")

    db.session.delete(repository)
    db.session.commit()

    flash('Repository deleted successfully', 'success')
    return redirect(url_for('repositories'))

@app.route('/repositories/delete-all', methods=['POST'])
@login_required
def delete_all_repositories():
    """Delete all repositories for the current user"""
    repositories = Repository.query.filter_by(user_id=current_user.id).all()
    
    if not repositories:
        flash('No repositories to delete', 'info')
        return redirect(url_for('repositories'))
    
    deleted_count = 0
    
    for repository in repositories:
        try:
            # Remove scheduled job
            try:
                scheduler.remove_job(f'backup_{repository.id}')
                logger.info(f"Removed scheduled job for repository {repository.id}")
            except:
                pass

            db.session.delete(repository)
            deleted_count += 1
            logger.info(f"Deleted repository: {repository.name}")
        except Exception as e:
            logger.error(f"Failed to delete repository {repository.id}: {str(e)}")
            continue
    
    if deleted_count > 0:
        db.session.commit()
        flash(f'Deleted {deleted_count} repository/repositories successfully', 'success')
        logger.info(f"Deleted {deleted_count} repositories for user {current_user.id}")
    else:
        flash('Failed to delete repositories', 'error')
    
    return redirect(url_for('repositories'))

@app.route('/repositories/<int:repo_id>/backup', methods=['POST'])
@login_required
def manual_backup(repo_id):
    repository = Repository.query.filter_by(id=repo_id, user_id=current_user.id).first_or_404()
    
    try:
        # Manual backups are already in app context, so no wrapper needed
        backup_service.backup_repository(repository)
        flash('Backup started successfully', 'success')
    except Exception as e:
        logger.error(f"Manual backup failed: {str(e)}")
        flash('Backup failed. Check logs for details.', 'error')
    
    return redirect(url_for('repositories'))

@app.route('/repositories/backup-all', methods=['POST'])
@login_required
def backup_all_repositories():
    """Trigger backups for all active repositories"""
    repositories = Repository.query.filter_by(user_id=current_user.id, is_active=True).all()
    
    if not repositories:
        flash('No active repositories to backup', 'info')
        return redirect(url_for('repositories'))
    
    backup_count = 0
    error_count = 0
    
    for repository in repositories:
        try:
            backup_service.backup_repository(repository)
            backup_count += 1
            logger.info(f"Triggered backup for repository: {repository.name}")
        except Exception as e:
            error_count += 1
            logger.error(f"Failed to trigger backup for {repository.name}: {str(e)}")
    
    if error_count == 0:
        flash(f'Started backup for {backup_count} repositories', 'success')
    else:
        flash(f'Started backup for {backup_count} repositories ({error_count} failed)', 'warning')
    
    return redirect(url_for('repositories'))

@app.route('/jobs')
@login_required
def backup_jobs():
    jobs = BackupJob.query.filter_by(user_id=current_user.id).order_by(BackupJob.created_at.desc()).all()
    has_running = any(job.status == 'running' for job in jobs)
    return render_template('backup_jobs.html', jobs=jobs, has_running=has_running)

@app.route('/health')
def health_check():
    local_time = datetime.now(LOCAL_TZ)
    utc_time = datetime.utcnow()
    return jsonify({
        'status': 'healthy', 
        'utc_time': utc_time.isoformat(),
        'local_time': local_time.isoformat(),
        'timezone': str(LOCAL_TZ),
        'timezone_name': local_time.strftime('%Z')
    })

@app.route('/api/scheduler/status')
@login_required
def scheduler_status():
    """Debug endpoint to check scheduled jobs"""
    jobs = []
    for job in scheduler.get_jobs():
        jobs.append({
            'id': job.id,
            'name': job.name,
            'next_run': job.next_run_time.isoformat() if job.next_run_time else None,
            'trigger': str(job.trigger)
        })
    return jsonify({
        'scheduler_running': scheduler.running,
        'scheduled_jobs': jobs,
        'total_jobs': len(jobs)
    })

@app.route('/api/test-backup/<int:repo_id>', methods=['POST'])
@login_required
def test_scheduled_backup(repo_id):
    """Test endpoint to simulate a scheduled backup (for debugging)"""
    repository = Repository.query.filter_by(id=repo_id, user_id=current_user.id).first_or_404()
    
    def test_backup_with_context():
        with app.app_context():
            try:
                # Refresh the repository object to ensure it's bound to the current session
                repo = Repository.query.get(repository.id)
                if repo and repo.is_active:
                    backup_service.backup_repository(repo)
                    return "Backup completed successfully"
                else:
                    return f"Repository {repository.id} not found or inactive"
            except Exception as e:
                logger.error(f"Error in test backup for repository {repository.id}: {e}", exc_info=True)
                return "An internal error occurred during the backup operation."
    
    try:
        result = test_backup_with_context()
        return jsonify({'success': True, 'message': result})
    except Exception as e:
        logger.error(f"Error in /api/test-backup endpoint for repository {repo_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'An internal error occurred.'}), 500

@app.route('/api/theme', methods=['POST'])
@login_required
def update_theme():
    data = request.get_json(silent=True) or {}
    theme = data.get('theme')
    accent = data.get('accent_color')

    if theme is None and accent is None:
        return jsonify({'success': False, 'error': 'Nothing to update'}), 400
    if theme is not None and theme not in ['dark', 'light']:
        return jsonify({'success': False, 'error': 'Invalid theme'}), 400
    if accent is not None and accent not in ACCENT_COLORS:
        return jsonify({'success': False, 'error': 'Invalid accent color'}), 400

    if theme is not None:
        current_user.theme = theme
    if accent is not None:
        current_user.accent_color = accent
    db.session.commit()
    return jsonify({'success': True, 'theme': current_user.theme, 'accent_color': current_user.accent_color})

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static', 'img'), 'ghbackup_ico.ico', mimetype='image/vnd.microsoft.icon')

def schedule_backup_job(repository):
    """Schedule a backup job for a repository"""
    global _scheduled_jobs
    
    if not repository.is_active:
        logger.info(f"Repository {repository.name} is inactive, not scheduling")
        return
    
    job_id = f'backup_{repository.id}'
    
    # Thread-safe check to prevent duplicate scheduling
    with _job_tracking_lock:
        if job_id in _scheduled_jobs:
            logger.warning(f"Job {job_id} already being scheduled, skipping duplicate")
            return
        
        # Mark this job as being scheduled
        _scheduled_jobs.add(job_id)
    
    logger.info(f"Attempting to schedule job {job_id} for repository {repository.name}")
    
    # Remove existing job if it exists - try multiple ways to ensure it's gone
    try:
        existing_job = scheduler.get_job(job_id)
        if existing_job:
            scheduler.remove_job(job_id)
            logger.info(f"Removed existing scheduled job: {job_id}")
            # Also remove from our tracking
            with _job_tracking_lock:
                _scheduled_jobs.discard(job_id)
        else:
            logger.info(f"No existing job found for {job_id}")
    except Exception as e:
        logger.warning(f"Could not remove existing job {job_id}: {e}")
    
    # Double-check that job is really gone
    if scheduler.get_job(job_id):
        logger.error(f"Job {job_id} still exists after removal attempt, aborting schedule")
        with _job_tracking_lock:
            _scheduled_jobs.discard(job_id)
        return
    
    # Create a wrapper function that includes Flask app context
    def backup_with_context():
        from datetime import datetime, timedelta  # Import inside function for closure scope
        
        with app.app_context():
            try:
                # Refresh the repository object to ensure it's bound to the current session
                repo = Repository.query.get(repository.id)
                if not repo or not repo.is_active:
                    logger.warning(f"Repository {repository.id} not found or inactive, skipping backup")
                    return
                
                # Multiple layers of duplicate prevention
                
                # 0. Auto-cleanup: Mark any long-running jobs as failed
                stuck_cutoff = datetime.utcnow() - timedelta(hours=2)
                stuck_jobs = BackupJob.query.filter_by(
                    repository_id=repository.id,
                    status='running'
                ).filter(
                    BackupJob.started_at < stuck_cutoff
                ).all()
                
                if stuck_jobs:
                    logger.warning(f"Found {len(stuck_jobs)} stuck running jobs for repository {repo.name}, cleaning up")
                    for stuck in stuck_jobs:
                        stuck.status = 'failed'
                        stuck.error_message = 'Job stuck for over 2 hours, automatically failed'
                        stuck.completed_at = datetime.utcnow()
                    db.session.commit()
                
                # 1. Check if there's already a running backup for this repository
                running_job = BackupJob.query.filter_by(
                    repository_id=repository.id, 
                    status='running'
                ).first()
                
                if running_job:
                    logger.warning(f"Backup already running for repository {repo.name} (job {running_job.id}), skipping")
                    return
                
                # 2. Check for very recent backups (within last 2 minutes) to prevent rapid duplicates
                recent_cutoff = datetime.utcnow() - timedelta(minutes=2)
                recent_backup = BackupJob.query.filter_by(
                    repository_id=repository.id
                ).filter(
                    BackupJob.started_at > recent_cutoff
                ).first()
                
                if recent_backup:
                    logger.warning(f"Recent backup found for repository {repo.name} (started at {recent_backup.started_at}), skipping to prevent duplicates")
                    return
                
                # 3. Use a file-based lock to prevent concurrent executions
                import fcntl
                import tempfile
                import os
                
                lock_file_path = os.path.join(tempfile.gettempdir(), f"backup_lock_{repository.id}")
                
                try:
                    lock_file = open(lock_file_path, 'w')
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    logger.info(f"Acquired file lock for repository {repo.name}")
                    
                    try:
                        logger.info(f"Starting scheduled backup for repository: {repo.name}")
                        backup_service.backup_repository(repo)
                        logger.info(f"Completed scheduled backup for repository: {repo.name}")
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                        lock_file.close()
                        try:
                            os.unlink(lock_file_path)
                        except:
                            pass
                        
                except (IOError, OSError) as lock_error:
                    logger.warning(f"Could not acquire lock for repository {repo.name}, another backup may be running: {lock_error}")
                    return
                
            except Exception as e:
                logger.error(f"Error in scheduled backup for repository {repository.id}: {e}", exc_info=True)
    
    # Create new schedule based on schedule_type
    if repository.schedule_type == 'hourly':
        trigger = CronTrigger(minute=0, timezone=LOCAL_TZ)
    elif repository.schedule_type == 'daily':
        trigger = CronTrigger(hour=2, minute=0, timezone=LOCAL_TZ)  # 2 AM local time
    elif repository.schedule_type == 'weekly':
        trigger = CronTrigger(day_of_week=0, hour=2, minute=0, timezone=LOCAL_TZ)  # Sunday 2 AM local time
    elif repository.schedule_type == 'monthly':
        trigger = CronTrigger(day=1, hour=2, minute=0, timezone=LOCAL_TZ)  # 1st of month 2 AM local time
    elif repository.schedule_type == 'custom':
        # Handle custom schedule
        hour = repository.custom_hour or 2
        minute = repository.custom_minute or 0
        interval = repository.custom_interval or 1
        unit = repository.custom_unit or 'days'
        
        if unit == 'days':
            # For daily intervals, use interval_trigger if more than 1 day
            if interval == 1:
                trigger = CronTrigger(hour=hour, minute=minute, timezone=LOCAL_TZ)  # Daily
            else:
                # Use interval trigger for multi-day schedules
                from apscheduler.triggers.interval import IntervalTrigger
                from datetime import datetime, time
                # Calculate next run time at the specified hour/minute in local timezone
                now = datetime.now(LOCAL_TZ)
                start_date = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if start_date <= now:
                    start_date = start_date + timedelta(days=1)
                trigger = IntervalTrigger(days=interval, start_date=start_date, timezone=LOCAL_TZ)
        elif unit == 'weeks':
            # For weekly intervals
            if interval == 1:
                trigger = CronTrigger(day_of_week=0, hour=hour, minute=minute, timezone=LOCAL_TZ)  # Every Sunday
            else:
                from apscheduler.triggers.interval import IntervalTrigger
                from datetime import datetime
                now = datetime.now(LOCAL_TZ)
                start_date = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                # Find next Sunday
                days_until_sunday = (6 - now.weekday()) % 7
                if days_until_sunday == 0 and start_date <= now:
                    days_until_sunday = 7
                start_date = start_date + timedelta(days=days_until_sunday)
                trigger = IntervalTrigger(weeks=interval, start_date=start_date, timezone=LOCAL_TZ)
        elif unit == 'months':
            # For monthly intervals
            if interval == 1:
                trigger = CronTrigger(day=1, hour=hour, minute=minute, timezone=LOCAL_TZ)  # 1st of every month
            else:
                from apscheduler.triggers.interval import IntervalTrigger
                from datetime import datetime
                now = datetime.now(LOCAL_TZ)
                start_date = now.replace(day=1, hour=hour, minute=minute, second=0, microsecond=0)
                if start_date <= now:
                    # Move to next month
                    if start_date.month == 12:
                        start_date = start_date.replace(year=start_date.year + 1, month=1)
                    else:
                        start_date = start_date.replace(month=start_date.month + 1)
                # Note: Using weeks approximation for months since APScheduler doesn't have months interval
                trigger = IntervalTrigger(weeks=interval*4, start_date=start_date, timezone=LOCAL_TZ)
        else:
            return  # Invalid unit
    else:
        return  # Manual only
    
    scheduler.add_job(
        func=backup_with_context,
        trigger=trigger,
        id=job_id,
        name=f'Backup {repository.name}',
        replace_existing=True,
        misfire_grace_time=60,  # Reduced from 5 minutes to 1 minute
        coalesce=True,  # Combine multiple pending executions
        max_instances=1  # Only one instance of this specific job can run
    )
    
    logger.info(f"Successfully scheduled backup job for {repository.name} with trigger: {trigger}")
    
    # Verify the job was actually added
    added_job = scheduler.get_job(job_id)
    if added_job:
        logger.info(f"Job {job_id} successfully scheduled, next run: {added_job.next_run_time}")
    else:
        logger.error(f"Failed to schedule job {job_id} - job not found after creation")
        # Remove from tracking if scheduling failed
        with _job_tracking_lock:
            _scheduled_jobs.discard(job_id)

# Initialize scheduler with existing repositories at startup
# This runs after all functions are defined
if not globals().get('_scheduler_startup_completed', False):
    try:
        with app.app_context():
            logger.info("Starting scheduler initialization at app startup...")
            
            # Log current scheduler state
            existing_jobs = scheduler.get_jobs()
            logger.info(f"Scheduler has {len(existing_jobs)} existing jobs before initialization")
            
            ensure_scheduler_initialized()
            
            # Log final state
            final_jobs = scheduler.get_jobs()
            backup_jobs = [job for job in final_jobs if job.id.startswith('backup_')]
            logger.info(f"Scheduler initialization completed. Total jobs: {len(final_jobs)}, Backup jobs: {len(backup_jobs)}")
            
            for job in backup_jobs:
                logger.info(f"Scheduled job: {job.id} -> next run: {job.next_run_time}")
            
            globals()['_scheduler_startup_completed'] = True
            
    except Exception as e:
        logger.error(f"Failed to initialize scheduler at startup: {e}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
else:
    logger.info("Scheduler startup initialization skipped - already completed")

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8080, debug=False)
