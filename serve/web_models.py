"""Switch a local web session between explicitly registered model run configs."""

import contextlib
import json
from pathlib import Path
import sys
import os
import tempfile

from serve import runconfig


class SwitchError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def close_model(engine, vision):
    for resource, method in ((engine, "close"), (vision, "shutdown")):
        close = getattr(resource, method, None)
        if close is not None:
            try:
                close()
            except Exception as exc:
                print(f"[strata] could not close the retired model resource: {exc}", file=sys.stderr)


class Catalog:
    def __init__(self, path, prepare):
        self.path = Path(path).resolve()
        self.prepare = prepare
        from serve.model_options import Profiles
        self.profiles = Profiles(self)

    def entries(self):
        rows = json.loads(self.path.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list):
            raise ValueError("The local model catalog must contain a list of run configs.")
        entries = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("config"), str):
                raise ValueError("Each local model needs a run config.")
            path = (self.path.parent / row["config"]).resolve()
            if not path.is_file():
                continue
            model = runconfig.load(path).get("model_name")
            if not isinstance(model, str) or not model or model in entries:
                raise ValueError("Each registered run config needs a unique model_name.")
            entries[model] = (path, row.get("offline") is True)
        return entries

    @contextlib.contextmanager
    def lease(self):
        # Multiple browser requests or standalone local servers can select from the same catalog.
        from strata_control.runtime import _lock_file, _unlock_file

        with self.path.with_suffix(".lock").open("a+b") as handle:
            if not _lock_file(handle.fileno(), exclusive=True):
                raise SwitchError("Another model switch is already in progress.", 409)
            try:
                yield
            finally:
                _unlock_file(handle.fileno())

    def configured_profile(self, svc, request):
        from serve.model_options import checked, configure, check_fit, machine
        row, config, base, offline = self.profiles.resolve(request)
        v = checked(request.get("options"), row)
        issues = check_fit(row, v, machine(), replacing=svc.loaded())["issues"]
        if issues:
            raise SwitchError(" ".join(issues), 409)
        return row, config, configure(base, v), offline

    def switch(self, svc, model, request=None):
        from serve.model_options import install_pack
        with self.lease(), svc.config_lock:
            if request is None and model == svc.model:
                return
            entry = self.entries().get(model)
            if request is not None:
                row, config, new, offline = self.configured_profile(svc, request)
                entry = (config, offline)
            if entry is None:
                raise SwitchError("This model is no longer available in the local catalog.", 404)
            with svc.status_lock:
                if svc.draining or svc.admission_reserved or svc.status.get("busy") or svc.status.get("queued"):
                    raise SwitchError("Finish the current request before switching models.", 409)
                svc.draining = True
            replacement = None
            unloaded = written = False
            backup = None
            try:
                config, offline = entry
                if request is not None:
                    if row["prepare"]:
                        install_pack(row, new)
                        self.profiles.resolve(request)
                    if config.exists():
                        backup = runconfig.save(config, new)
                    else:
                        with tempfile.NamedTemporaryFile(dir=config.parent, delete=False, mode="w",
                                                        encoding="utf-8") as f:
                            json.dump(new, f, indent=2)
                        os.replace(f.name, config)
                    written = True
                replacement = self.prepare(config, svc.offline or offline)
                if replacement.model != model:
                    raise SwitchError("The selected run config changed. Refresh the model list.", 409)
                result = svc.unload()
                if result not in ("unloaded", "not loaded"):
                    raise SwitchError("The current model could not be unloaded for the switch.", 409)
                unloaded = result == "unloaded"
                try:
                    self.profiles.guard(model)
                except ValueError as exc:
                    raise SwitchError(str(exc), 409) from exc
                replacement.load()
                if not replacement.loaded():
                    raise SwitchError("The selected model did not finish loading.")
                previous_engine, previous_vision = svc.engine, svc.vision
                svc.adopt_model(replacement)
                replacement = None
                close_model(previous_engine, previous_vision)
            except (Exception, SystemExit) as exc:
                if replacement is not None:
                    close_model(replacement.engine, replacement.vision)
                if written:
                    if backup is None:
                        config.unlink(missing_ok=True)
                    else:
                        os.replace(backup, config)
                svc.restore_ready_timeout()
                if unloaded:
                    try:
                        svc.load()
                    except Exception as restore_error:
                        print(f"[strata] could not reload the previous model: {restore_error}", file=sys.stderr)
                if isinstance(exc, (SwitchError, ValueError)):
                    raise
                print(f"[strata] model switch failed: {exc}", file=sys.stderr, flush=True)
                raise SwitchError("The selected model could not load. See the Strata server log.") from exc
            finally:
                with svc.admission_changed:
                    svc.draining = False
                    svc.admission_changed.notify_all()

