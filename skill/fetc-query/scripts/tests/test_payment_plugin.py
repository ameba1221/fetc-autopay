import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PLUGIN=Path(__file__).resolve().parents[2]/'plugin/__init__.py'


class PluginTests(unittest.TestCase):
    def load(self):
        spec=importlib.util.spec_from_file_location('test_fetc_native_plugin',PLUGIN)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module

    def register_for(self,home):
        factories=[]
        ctx=SimpleNamespace(register_platform_handler=lambda platform,factory:factories.append((platform,factory)))
        with patch.dict(sys.modules,{'hermes_constants':SimpleNamespace(get_hermes_home=lambda:Path(home))}):
            self.load().register(ctx)
        return factories

    def test_default_only_and_family_is_untouched(self):
        factories=self.register_for(Path.home()/'.hermes')
        self.assertEqual(len(factories),1);self.assertEqual(factories[0][0],'line')
        factories[0][1](None,SimpleNamespace(_hermes_profile_name='family'))
        self.assertEqual(self.register_for(Path.home()/'.hermes/profiles/family'),[])

    def test_live_frozen_router_requires_restart_without_mutation(self):
        factory=self.register_for(Path.home()/'.hermes')[0][1]
        with self.assertRaisesRegex(RuntimeError,'external_gateway_restart_required'):
            factory(SimpleNamespace(frozen=True),SimpleNamespace(_hermes_profile_name='default',_bot_user_id='fixture'))


if __name__=='__main__':unittest.main()
