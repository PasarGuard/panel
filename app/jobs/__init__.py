import glob
import importlib
from os.path import basename, dirname, join

modules = glob.glob(join(dirname(__file__), "*.py"))

for file in modules:
    name = basename(file).replace(".py", "")
    if name.startswith("_"):
        continue

    # Under the proper package path, so that multiprocessing pickling works, and only once: a job that another job
    # imported already would get a second copy with its own state.
    importlib.import_module(f"{__name__}.{name}")
