import ast
import logging
import logging.handlers
from pathlib import Path
import unittest
from unittest.mock import Mock


class SocketLoggingTests(unittest.TestCase):
    def handler(self):
        path = Path(__file__).resolve().parents[1] / 'src/components/frontend_OLD/app.py'
        tree = ast.parse(path.read_text())
        definition = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == 'MySocketHandler')
        socketio = Mock()
        namespace = {'logging': logging, 'socketio': socketio}
        exec(compile(ast.Module(body=[definition], type_ignores=[]), str(path), 'exec'), namespace)
        return namespace['MySocketHandler'](), socketio

    def test_interpolated_message_is_text(self):
        handler, socketio = self.handler()
        handler.emit(logging.LogRecord('test', 20, '', 1, 'value %s', (42,), None))
        socketio.emit.assert_called_once_with('log', 'value 42')

    def test_non_text_message_with_formatter_is_text(self):
        handler, socketio = self.handler()
        handler.setFormatter(logging.Formatter('%(message)s'))
        handler.emit(logging.LogRecord('test', 20, '', 1, {'value': 42}, (), None))
        socketio.emit.assert_called_once_with('log', "{'value': 42}")

    def test_broken_formatter_falls_back_to_message(self):
        handler, socketio = self.handler()
        formatter = Mock()
        formatter.format.side_effect = ValueError('invalid formatting')
        handler.setFormatter(formatter)
        handler.emit(logging.LogRecord('test', 20, '', 1, 'message', (), None))
        socketio.emit.assert_called_once_with('log', 'message')


if __name__ == '__main__':
    unittest.main()
