from .cli import main

# The guard matters on macOS: worker processes re-import this module, and without it each worker
# would start the whole command again.
if __name__ == "__main__":
    main()
