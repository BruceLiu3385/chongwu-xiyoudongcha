from app import create_app, recover_on_start


application = create_app()
recover_on_start(application)
