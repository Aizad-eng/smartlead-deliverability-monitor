# The parent process must never open the SQLite file: a forked child would inherit
# its lock state and hang. So no preload, and the scheduler starts inside the worker.
import os
bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
workers = 1
worker_class = 'gthread'
threads = 8
timeout = 180
preload_app = False


def post_worker_init(worker):
    import app
    app.start_scheduler()
