import unittest
from unittest.mock import patch

import config
from lablord import cli


class PortDefaults(unittest.TestCase):
    def test_serve_reads_config_and_explicit_port_overrides_it(self):
        with patch.object(config, "DEFAULT_PORT", 19912, create=True):
            parser = cli._build_parser()
            self.assertEqual(parser.parse_args(["serve"]).port, 19912)
            self.assertEqual(parser.parse_args(["serve", "--port", "19913"]).port, 19913)