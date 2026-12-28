import os
import re
import shutil
import zipfile
import tarfile
import logging
from datetime import datetime, timedelta
from pathlib import Path
# PyGithub and requests are imported inside the methods that use them, so the
# idle web process doesn't keep these heavy modules (~30 MB) in memory.
from models import db, BackupJob, RELEASE_MODES
from urllib.parse import quote, urlparse

logger = logging.getLogger(__name__)

class BackupService:
    # Folder inside each backup that holds downloaded release files
    RELEASES_DIR_NAME = '_releases'

    def __init__(self):
        self.backup_base_dir = Path('/app/backups')
        self.backup_base_dir.mkdir(exist_ok=True)
    
    def _extract_github_username(self, repo_url):
        """Extract GitHub username from repository URL
        
        Handles both formats:
        - https://github.com/username/repo
        - git@github.com:username/repo.git
        """
        try:
            # Parse the URL
            if repo_url.startswith('git@'):
                # git@github.com:username/repo.git
                parts = repo_url.split(':')[1].split('/')
                username = parts[0]
            else:
                # https://github.com/username/repo
                parts = repo_url.rstrip('/').split('/')
                username = parts[-2]  # Second to last part
            
            return username.strip()
        except (IndexError, AttributeError):
            logger.warning(f"Could not extract username from URL: {repo_url}, using 'unknown'")
            return 'unknown'

    def delete_repository_backups(self, repository):
        """Delete all backups for a repository, including the repository's backup folder itself"""
        github_username = self._extract_github_username(repository.url)
        user_backup_dir = self.backup_base_dir / github_username
        repo_backup_dir = user_backup_dir / repository.name

        if repo_backup_dir.exists():
            try:
                shutil.rmtree(repo_backup_dir)
                logger.info(f"Removed backup folder: {repo_backup_dir}")
            except Exception as e:
                logger.error(f"Failed to remove backup folder {repo_backup_dir}: {str(e)}")

        # Remove the now-empty username folder if no other repositories still use it
        try:
            if user_backup_dir.exists() and not any(user_backup_dir.iterdir()):
                user_backup_dir.rmdir()
                logger.info(f"Removed empty username backup folder: {user_backup_dir}")
        except Exception as e:
            logger.error(f"Failed to remove username backup folder {user_backup_dir}: {str(e)}")

    def backup_repository(self, repository):
        """Backup a repository according to its settings"""
        logger.info(f"Starting backup for repository: {repository.name}")
        
        # Check if there's already a running backup for this repository
        existing_running_job = BackupJob.query.filter_by(
            repository_id=repository.id,
            status='running'
        ).first()
        
        if existing_running_job:
            logger.warning(f"Backup already running for repository {repository.name} (job {existing_running_job.id}), skipping")
            return
        
        # Also check for very recent backups (within last 30 seconds) to prevent rapid duplicates
        recent_cutoff = datetime.utcnow() - timedelta(seconds=30)
        recent_job = BackupJob.query.filter_by(
            repository_id=repository.id
        ).filter(
            BackupJob.started_at > recent_cutoff
        ).first()
        
        if recent_job:
            logger.warning(f"Very recent backup found for repository {repository.name} (started at {recent_job.started_at}), skipping to prevent duplicates")
            return
        
        # Auto-cleanup: Check for and clean up any orphaned temp directories
        github_username = self._extract_github_username(repository.url)
        user_backup_dir = self.backup_base_dir / github_username
        repo_backup_dir = user_backup_dir / repository.name
        if repo_backup_dir.exists():
            self._cleanup_temp_directories(repo_backup_dir)
        
        # Create backup job record
        backup_job = BackupJob(
            user_id=repository.user_id,
            repository_id=repository.id,
            status='running',
            started_at=datetime.utcnow()
        )
        db.session.add(backup_job)
        
        # Commit immediately to make this job visible to other processes/threads
        try:
            db.session.commit()
            logger.info(f"Created backup job {backup_job.id} for repository {repository.name}")
        except Exception as e:
            logger.error(f"Failed to commit backup job creation: {e}")
            db.session.rollback()
            return
        
        temp_clone_dir = None
        try:
            # Extract GitHub username from repository URL
            github_username = self._extract_github_username(repository.url)
            
            # Create GitHub-username-specific backup directory
            user_backup_dir = self.backup_base_dir / github_username
            user_backup_dir.mkdir(exist_ok=True)
            
            # Create repository-specific backup directory
            repo_backup_dir = user_backup_dir / repository.name
            repo_backup_dir.mkdir(exist_ok=True)
            
            # Generate timestamp for this backup with microseconds for uniqueness
            timestamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
            backup_name = f"{repository.name}_{timestamp[:19]}"  # Keep readable format for backup name
            
            # Create unique temporary directory and ensure it's clean
            temp_clone_dir = repo_backup_dir / f"temp_{timestamp}"
            
            # Ensure temp directory doesn't exist and create it
            retry_count = 0
            max_retries = 5
            while temp_clone_dir.exists() and retry_count < max_retries:
                logger.warning(f"Temp directory already exists, removing: {temp_clone_dir}")
                try:
                    shutil.rmtree(temp_clone_dir)
                    break
                except (OSError, PermissionError) as e:
                    retry_count += 1
                    if retry_count >= max_retries:
                        raise Exception(f"Unable to clean temp directory after {max_retries} attempts: {e}")
                    # Add a small delay and try with a new timestamp
                    import time
                    time.sleep(0.1)
                    timestamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
                    temp_clone_dir = repo_backup_dir / f"temp_{timestamp}"
            
            temp_clone_dir.mkdir(parents=True, exist_ok=False)
            
            self._clone_repository(repository, temp_clone_dir)

            # Download release files into the backup if enabled for this repository
            self._download_releases(repository, temp_clone_dir / self.RELEASES_DIR_NAME)

            # Create backup in specified format
            backup_path = self._create_backup(
                temp_clone_dir, 
                repo_backup_dir, 
                backup_name, 
                repository.backup_format
            )
            
            # Clean up old backups based on retention policy
            self._cleanup_old_backups(repo_backup_dir, repository.retention_count, repository.backup_format)
            
            # Update backup job record
            backup_job.status = 'completed'
            backup_job.backup_path = str(backup_path)
            backup_job.file_size = self._get_file_size(backup_path)
            backup_job.completed_at = datetime.utcnow()
            
            # Update repository last backup time
            repository.last_backup = datetime.utcnow()
            
            logger.info(f"Backup completed successfully: {backup_path}")
        
        except Exception as e:
            logger.error(f"Backup failed for repository {repository.name}: {str(e)}")
            backup_job.status = 'failed'
            backup_job.error_message = str(e)
            backup_job.completed_at = datetime.utcnow()
            
            # Ensure we commit the failed status immediately
            try:
                db.session.commit()
            except Exception as commit_error:
                logger.error(f"Failed to commit backup job failure status: {commit_error}")
        
        finally:
            # Always clean up temporary directory
            if temp_clone_dir and temp_clone_dir.exists():
                try:
                    logger.info(f"Cleaning up temporary directory: {temp_clone_dir}")
                    shutil.rmtree(temp_clone_dir)
                except Exception as cleanup_error:
                    logger.error(f"Failed to cleanup temp directory {temp_clone_dir}: {cleanup_error}")
                    # Try force cleanup
                    try:
                        import stat
                        def handle_remove_readonly(func, path, exc):
                            if exc[1].errno == 13:  # Permission denied
                                os.chmod(path, stat.S_IWRITE)
                                func(path)
                            else:
                                raise
                        shutil.rmtree(temp_clone_dir, onerror=handle_remove_readonly)
                        logger.info(f"Force cleaned temp directory: {temp_clone_dir}")
                    except Exception as force_error:
                        logger.error(f"Could not force clean temp directory: {force_error}")
            
            # Final commit to ensure all changes are saved
            try:
                db.session.commit()
            except Exception as final_commit_error:
                logger.error(f"Failed final commit for backup job: {final_commit_error}")
                # Try to rollback to prevent session issues
                try:
                    db.session.rollback()
                except:
                    pass
    
    def _clone_repository(self, repository, clone_dir):
        """Clone a repository to the specified directory"""
        clone_url = repository.url
        
        # If it's a private repository and we have a token, modify the URL
        token = repository.effective_token
        if repository.token_mode == 'global' and not token:
            logger.warning(f"{repository.name} uses the global GitHub token, but none is saved in Settings; continuing without a token")
        if token:
            if clone_url.startswith('https://github.com/'):
                # Convert https://github.com/user/repo to https://token@github.com/user/repo
                clone_url = clone_url.replace('https://github.com/', f'https://{token}@github.com/')
        
        # Clean up any existing temp directories for this repository first
        self._cleanup_temp_directories(clone_dir.parent)
        
        # Ensure the clone directory is completely clean before starting
        if clone_dir.exists():
            logger.warning(f"Clone directory exists before cloning, removing: {clone_dir}")
            try:
                shutil.rmtree(clone_dir)
            except Exception as e:
                logger.error(f"Failed to remove existing clone directory: {e}")
                raise Exception(f"Cannot clean clone directory: {e}")
        
        # Recreate the directory to ensure it's empty
        clone_dir.mkdir(parents=True, exist_ok=False)
        
        # Clone the repository with error handling
        try:
            # Use git command directly for better error handling
            import subprocess
            git_cmd = [
                'git', 'clone', 
                '--depth=1', 
                '--verbose',
                '--config', 'core.autocrlf=false',  # Prevent line ending issues
                '--config', 'core.filemode=false',  # Prevent permission issues
                clone_url, 
                str(clone_dir)
            ]
            
            result = subprocess.run(
                git_cmd, 
                capture_output=True, 
                text=True, 
                timeout=300,  # 5 minute timeout
                cwd=str(clone_dir.parent)
            )
            
            if result.returncode != 0:
                # Git can repeat the clone URL in its errors; keep the token out of logs and job history
                stdout, stderr = result.stdout, result.stderr
                if token:
                    stdout, stderr = stdout.replace(token, '***'), stderr.replace(token, '***')
                error_msg = f"Git clone failed with exit code {result.returncode}\n"
                error_msg += f"stdout: {stdout}\n"
                error_msg += f"stderr: {stderr}"
                logger.error(error_msg)
                raise Exception(f"Git clone failed: {stderr}")
            
            logger.info(f"Repository cloned successfully to: {clone_dir}")
            
        except subprocess.TimeoutExpired:
            logger.error(f"Git clone timed out for repository: {repository.url}")
            raise Exception("Git clone operation timed out")
        except Exception as e:
            logger.error(f"Git clone failed for {repository.url}: {str(e)}")
            # Clean up on failure
            if clone_dir.exists():
                try:
                    shutil.rmtree(clone_dir)
                except:
                    pass
            raise e
    
    def _parse_owner_repo(self, repo_url):
        """Return (owner, repo_name) for a GitHub URL, or None if it is not a GitHub URL"""
        if repo_url.startswith('git@'):
            # git@github.com:owner/repo.git
            host, _, path = repo_url[len('git@'):].partition(':')
        else:
            parsed = urlparse(repo_url)
            host, path = parsed.hostname or '', parsed.path

        if host.lower() != 'github.com':
            return None

        path_parts = path.strip('/').split('/')
        if len(path_parts) < 2:
            return None

        repo_name = path_parts[1]
        if repo_name.endswith('.git'):
            repo_name = repo_name[:-4]
        return path_parts[0], repo_name

    def _safe_filename(self, name):
        """Make a release tag or asset name safe to use as a single path component"""
        safe = re.sub(r'[^A-Za-z0-9._-]', '_', name).strip('.')
        return safe or 'unnamed'

    def _download_file(self, url, destination, headers):
        """Stream a file from the GitHub API to disk"""
        import requests
        with requests.get(url, headers=headers, stream=True, timeout=(30, 300), allow_redirects=True) as response:
            response.raise_for_status()
            with open(destination, 'wb') as f:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

    def _download_releases(self, repository, releases_dir):
        """Download release assets and source archives according to the repository's release mode"""
        release_mode = repository.release_mode or 'none'
        if release_mode not in RELEASE_MODES:
            logger.warning(f"Unknown release mode '{release_mode}' for {repository.name}, skipping releases")
            return
        if release_mode == 'none':
            return

        owner_repo = self._parse_owner_repo(repository.url)
        if not owner_repo:
            raise Exception(f"Cannot back up releases: not a GitHub repository URL: {repository.url}")
        owner, repo_name = owner_repo

        token = repository.effective_token
        from github import Github
        g = Github(token, per_page=100) if token else Github(per_page=100)
        gh_repo = g.get_repo(f"{owner}/{repo_name}")

        # The API returns releases newest first; drafts are not published releases
        limit = RELEASE_MODES[release_mode]
        releases = []
        for release in gh_repo.get_releases():
            if release.draft:
                continue
            releases.append(release)
            if limit is not None and len(releases) >= limit:
                break

        if not releases:
            logger.info(f"No releases found for {repository.name}")
            return

        logger.info(f"Downloading {len(releases)} release(s) for {repository.name} (mode: {release_mode})")
        releases_dir.mkdir(parents=True, exist_ok=True)

        # Every file fetched through the API counts against the rate limit (only 60
        # requests/hour without a token). Public files are therefore downloaded from
        # their regular github.com URLs; private ones are only reachable via the API.
        use_api = gh_repo.private
        base_headers = {'User-Agent': 'GithubBackup-docker'}
        if use_api and token:
            base_headers['Authorization'] = f'token {token}'

        for release in releases:
            tag = release.tag_name or f"release_{release.id}"
            release_dir = releases_dir / self._safe_filename(tag)
            release_dir.mkdir(parents=True, exist_ok=True)

            # Source code archive of the tagged commit
            if use_api:
                source_url = release.zipball_url
            else:
                source_url = f"{gh_repo.html_url}/archive/refs/tags/{quote(tag)}.zip"
            if release.zipball_url:
                self._download_file(
                    source_url,
                    release_dir / f"{self._safe_filename(repo_name)}-{self._safe_filename(tag)}-source.zip",
                    base_headers
                )

            # Uploaded release assets (binaries, packages, etc.)
            asset_headers = dict(base_headers, Accept='application/octet-stream')
            # release.assets is part of the release listing, so it needs no extra API request
            for asset in release.assets:
                asset_url = asset.url if use_api else asset.browser_download_url
                self._download_file(asset_url, release_dir / self._safe_filename(asset.name), asset_headers)

            logger.info(f"Downloaded release {tag} for {repository.name}")

    def _cleanup_temp_directories(self, repo_backup_dir):
        """Clean up old temporary directories that might be left behind"""
        try:
            if not repo_backup_dir.exists():
                return
                
            temp_dirs = [d for d in repo_backup_dir.iterdir() if d.is_dir() and d.name.startswith('temp_')]
            current_time = datetime.utcnow().timestamp()
            
            for temp_dir in temp_dirs:
                try:
                    # Remove temp directories older than 10 minutes or any that exist from failed jobs
                    dir_age = current_time - temp_dir.stat().st_mtime
                    if dir_age > 600:  # 10 minutes
                        logger.info(f"Cleaning up old temp directory: {temp_dir}")
                        shutil.rmtree(temp_dir)
                    elif not any(temp_dir.iterdir()):  # Empty directory
                        logger.info(f"Cleaning up empty temp directory: {temp_dir}")
                        shutil.rmtree(temp_dir)
                except (OSError, PermissionError) as e:
                    logger.warning(f"Failed to remove temp directory {temp_dir}: {e}")
                    # Try to force remove if it's a permission issue
                    try:
                        import stat
                        def handle_remove_readonly(func, path, exc):
                            if exc[1].errno == 13:  # Permission denied
                                os.chmod(path, stat.S_IWRITE)
                                func(path)
                            else:
                                raise
                        shutil.rmtree(temp_dir, onerror=handle_remove_readonly)
                        logger.info(f"Force removed temp directory: {temp_dir}")
                    except Exception as force_error:
                        logger.error(f"Could not force remove temp directory {temp_dir}: {force_error}")
                        
        except Exception as e:
            logger.warning(f"Failed to cleanup temp directories: {e}")
    
    def _create_backup(self, source_dir, backup_dir, backup_name, backup_format):
        """Create backup in the specified format"""
        if backup_format == 'folder':
            # Just copy the folder structure
            backup_path = backup_dir / backup_name
            shutil.copytree(source_dir, backup_path, ignore=shutil.ignore_patterns('.git'))
            return backup_path
            
        elif backup_format == 'zip':
            backup_path = backup_dir / f"{backup_name}.zip"
            with zipfile.ZipFile(backup_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zipf:
                for root, dirs, files in os.walk(source_dir):
                    # Skip .git directory
                    if '.git' in dirs:
                        dirs.remove('.git')
                    
                    for file in files:
                        file_path = Path(root) / file
                        arcname = file_path.relative_to(source_dir)
                        zipf.write(file_path, arcname)
            return backup_path
            
        elif backup_format == 'tar.gz':
            backup_path = backup_dir / f"{backup_name}.tar.gz"
            with tarfile.open(backup_path, 'w:gz') as tarf:
                for root, dirs, files in os.walk(source_dir):
                    # Skip .git directory
                    if '.git' in dirs:
                        dirs.remove('.git')
                    
                    for file in files:
                        file_path = Path(root) / file
                        arcname = file_path.relative_to(source_dir)
                        tarf.add(file_path, arcname)
            return backup_path
        
        else:
            raise ValueError(f"Unsupported backup format: {backup_format}")
    
    def _cleanup_old_backups(self, backup_dir, retention_count, backup_format):
        """Remove old backups beyond retention count"""
        if backup_format == 'folder':
            pattern = '*'
            backups = [d for d in backup_dir.iterdir() if d.is_dir() and not d.name.startswith('temp_')]
        elif backup_format == 'zip':
            pattern = '*.zip'
            backups = list(backup_dir.glob(pattern))
        elif backup_format == 'tar.gz':
            pattern = '*.tar.gz'
            backups = list(backup_dir.glob(pattern))
        else:
            return
        
        # Sort by modification time (newest first)
        backups.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        
        # Remove backups beyond retention count
        for backup_to_remove in backups[retention_count:]:
            try:
                if backup_to_remove.is_dir():
                    shutil.rmtree(backup_to_remove)
                else:
                    backup_to_remove.unlink()
                logger.info(f"Removed old backup: {backup_to_remove}")
            except Exception as e:
                logger.error(f"Failed to remove old backup {backup_to_remove}: {str(e)}")
    
    def _get_file_size(self, path):
        """Get file or directory size in bytes"""
        path = Path(path)
        if path.is_file():
            return path.stat().st_size
        elif path.is_dir():
            return sum(f.stat().st_size for f in path.rglob('*') if f.is_file())
        return 0
    
    def verify_github_access(self, repo_url, github_token=None):
        """Verify if we can access a GitHub repository"""
        try:
            # Parse the URL and check the hostname
            parsed = urlparse(repo_url)
            if parsed.hostname and parsed.hostname.lower() == "github.com":
                # Path is of the form /owner/repo(.git)? or /owner/repo/
                path_parts = parsed.path.strip("/").split("/")
                if len(path_parts) >= 2:
                    owner = path_parts[0]
                    repo_name = path_parts[1]
                    if repo_name.endswith('.git'):
                        repo_name = repo_name[:-4]

                    from github import Github
                    if github_token:
                        g = Github(github_token)
                    else:
                        g = Github()  # Anonymous access for public repos

                    repo = g.get_repo(f"{owner}/{repo_name}")
                    return True, f"Repository access verified: {repo.full_name}"

            return False, "Invalid GitHub repository URL"

        except Exception as e:
            return False, f"Repository access failed: {str(e)}"
