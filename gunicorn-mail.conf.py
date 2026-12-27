# Start watchers only in the actual Gunicorn worker (not the build/preflight).
def post_worker_init(worker):
    from app import mail_bridge
    mail_bridge.start()

def worker_exit(server, worker):
    from app import mail_bridge
    mail_bridge.stop.set()
