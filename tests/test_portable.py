"""Portable launch policy. No network, existing settings or GPUs needed."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import portable as app
from serve import nano_web


def card(idx, gib=24):
    return {"index":idx, "total":gib*1024, "free":gib*1024, "arch":"86"}


class Hardware(unittest.TestCase):
    def test_pair_order(self):
        hw={"cards":[card(1),card(0)]}
        self.assertEqual(app.select_cards(hw),[card(0),card(1)])
        self.assertEqual(app.select_cards(hw,"1,0"),[card(1),card(0)])
        self.assertEqual(app.select_cards(hw,"1"),[card(1)])

    def test_unequal(self):
        hw={"cards":[card(0,8),card(1)]}
        self.assertEqual(app.select_cards(hw),[card(1)])
        hw["cards"].append(card(2,20))
        self.assertEqual(app.select_cards(hw),[card(2,20),card(1)])

    def test_bad_input(self):
        for ids in ("1,1","0,1,2","0,-1","0;1","4"):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                app.select_cards({"cards":[card(0),card(1)]},ids)
        with self.assertRaises(ValueError):
            app.select_cards({"cards":[]})

    def test_low_memory_prevents_load(self):
        hw={"cards":[card(0),card(1)],"available":70,"commit":80}
        with patch.object(nano_web,"devices",return_value=[0,1]):
            self.assertFalse(nano_web.fit(hw,False)["issues"])
            hw["cards"][0]["free"]=500
            self.assertTrue(nano_web.fit(hw,False)["issues"])

    def test_nano_launch_flags(self):
        preset=app.read(app.SRC/"nano/preset.json")
        with patch.object(nano_web,"preset",return_value=preset):
            v=nano_web.read_nano(dict(app.read(app.SRC/"profiles"/app.NANO),gpu=[0,1]))
            self.assertEqual((v["context"],v["workers"],v["spec"],v["draft"]),(262144,4,3,512))
            self.assertTrue(preset["segments"])
            self.assertEqual(nano_web.devices(),[0,1])


class Isolation(unittest.TestCase):
    def test_external_server_is_not_reused(self):
        with patch.object(app,"request",return_value={"service":"strata","portable_id":"xyz"}):
            self.assertFalse(app.is_ours(14565,"abc"))
            self.assertTrue(app.is_ours(14565,"xyz"))

    def test_port_collision(self):
        with app.socket.socket() as s:
            s.bind((app.HOST,0))
            s.listen()
            port=s.getsockname()[1]
            with self.assertRaises(RuntimeError):
                app.free_port(port,True)
            if port<65535:
                self.assertNotEqual(app.free_port(port),port)

    def test_renamed_root(self):
        with TemporaryDirectory() as d:
            root=Path(d).resolve()/"مجلد 1"
            models=root/"Strata-data/models"
            models.mkdir(parents=True)
            with patch.object(app,"ROOT",root):
                saved=app.stored(models)
                self.assertEqual(saved,"Strata-data/models")
                self.assertEqual(app.stored(root.parent),str(root.parent))
            dest=root.rename(root.with_name("portable copy"))
            with patch.object(app,"ROOT",dest):
                opts=SimpleNamespace(models=None,choose=False,check=True)
                self.assertEqual(app.model_root(opts,{"models":saved}),dest/saved)
                opts.models=dest/"Strata-data"
                self.assertEqual(app.model_root(opts,{}),dest/saved)

    def test_folder_contents_never_supply_commands(self):
        with TemporaryDirectory() as d:
            folder=Path(d)
            (folder/"strata-mistral5-nano.json").write_text('{"exe":"untrusted"}')
            (folder/"web-models.local.json").write_text('[{"config":"other.json"}]')
            self.assertFalse(app.discover(folder))
            (folder/"consolidated-00001-of-00004.safetensors").touch()
            cfg,root=app.discover(folder)[app.NANO]
            self.assertEqual(root,folder)
            self.assertNotIn("exe",cfg)

    def test_saved_settings_relocated(self):
        with TemporaryDirectory() as d, patch.object(app,"STATE",Path(d)), \
                patch.object(nano_web,"preset",return_value=app.read(app.SRC/"nano/preset.json")):
            fresh=dict(app.read(app.SRC/"profiles"/app.NANO),gpu=[0,1],model_dir="before")
            old=app.retain(fresh,app.NANO,[0,1])
            old["sampling"]["temperature"]=.2
            old["exe"]="bogus"
            app.save(app.STATE/app.NANO,old)
            new=dict(app.read(app.SRC/"profiles"/app.NANO),gpu=[0,1],model_dir="after")
            cfg=app.retain(new,app.NANO,[0,1])
            self.assertEqual(cfg["sampling"]["temperature"],.2)
            self.assertNotIn("exe",cfg)
            self.assertEqual(cfg["model_dir"],"after")

    def test_opencode_uses_local_port_and_vision_capabilities(self):
        with TemporaryDirectory() as d:
            scratch=Path(d)
            with patch.multiple(app,BASE=scratch,STATE=scratch,CATALOG=scratch/"catalog.json"):
                app.save(app.CATALOG,[{"config":f} for f in app.PROFILES])
                for f in app.PROFILES:
                    app.save(scratch/f,app.read(app.SRC/"profiles"/f))
                app.write_opencode({"port":15500})
                cfg=json.loads((scratch/"opencode.json").read_text("utf8"))
                self.assertEqual(list(cfg["provider"]),["strata-portable"])
                provider=cfg["provider"]["strata-portable"]
                self.assertEqual(provider["options"]["baseURL"],"http://127.0.0.1:15500/v1")
                models=provider["models"]
                self.assertEqual(len(models),4)
                self.assertEqual(sum(v["attachment"] for v in models.values()),2)
                self.assertTrue(all(m["tool_call"] for m in models.values()))


if __name__=="__main__":
    unittest.main()
