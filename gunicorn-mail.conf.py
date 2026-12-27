# Start watchers only in the actual Gunicorn worker (not the build/preflight).
def post_worker_init(worker):
    from app import mail_bridge, star_gateway
    mail_bridge.start()
    star_gateway.start()

def worker_exit(server, worker):
    from app import mail_bridge, star_gateway
    mail_bridge.stop.set()
    star_gateway.stop.set()
