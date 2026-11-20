"""Opt-in AX checks and MCP probes without model requests or repository writes."""

import json
import os
from pathlib import Path
import unittest
import uuid

from ax_local.api.ax_runner import AxAgentRunner


PROBE = r'''
import json
from pathlib import Path
from popot_agents.tools import execute_tool
from popot_agents.worker.mcp_client import discover_tools, call_tool
test = "def test_postgres():\n import psycopg\n with psycopg.connect() as c:\n  assert c.execute('SELECT 1').fetchone() == (1,)\n"
execute_tool('write_file', {'path':'checks-probe/test_database.py','content':test}, ['write_file'])
result = json.loads(execute_tool('run_checks', {'directory':'checks-probe',
    'command':['python','-m','pytest','-q','-rs'],'postgres':True}, ['run_checks'], timeout_seconds=45))
assert result['exit_code'] == 0 and not result['timed_out'], result
assert '1 passed' in result['summary'], result
assert (Path('/workspace') / result['output_path']).is_file()
roles = json.loads(Path('/tmp/tooling-role.json').read_text())
github_roles = {}
for role, config in roles.items():
    catalog = discover_tools({'github':config['mcpServers']['github']}, timeout_seconds=45)
    assert len(catalog) == len(config['mcpServers']['github']['tools']), role
    github_roles[role] = len(catalog)
servers = {name:roles['qa_engineer']['mcpServers'][name] for name in ('github','sonarqube')}
catalog = discover_tools(servers, timeout_seconds=60)
expected = sum(len(server['tools']) for server in servers.values())
assert len(catalog) == expected, (len(catalog),expected)
gate = call_tool(servers['sonarqube'], 'get_project_quality_gate_status',
    {'projectKey':'YauheniPo_popot-agents','pullRequest':'63'}, timeout_seconds=30)
assert json.loads(gate)['status'] in ('OK','ERROR','NONE'), gate
alerts = call_tool(servers['github'], 'list_code_scanning_alerts',
    {'owner':'YauheniPo','repo':'popot-agents','state':'open','perPage':1}, timeout_seconds=30)
assert alerts is not None
secrets = call_tool(servers['github'], 'list_secret_scanning_alerts',
    {'owner':'YauheniPo','repo':'popot-agents','state':'open','perPage':1}, timeout_seconds=30)
assert secrets is not None
print(json.dumps({'checks':'passed','postgres':'isolated','github_roles':github_roles,'mcp_tools':len(catalog),
                  'sonar_read':'passed','github_security_read':'passed','secret_alert_read':'passed'}))
'''


@unittest.skipUnless(os.getenv('AX_TEST_TOOLING_LIVE'), 'requires local AX, GitHub and Sonar credentials')
class ToolingLiveTests(unittest.TestCase):
    def test_checks_and_read_tools_survive_data_resume(self):
        image = Path(os.environ['AX_LOCAL_WORKER_IMAGE_FILE']).read_text().strip()
        roles = {name:json.loads(Path('/app/config/roles',name+'.json').read_text()) for name in (
            'backend_engineer','code_reviewer','frontend_engineer','qa_engineer','security_engineer')}
        runner = AxAgentRunner(image, 'diagnostic-no-llm', 'http://127.0.0.1:1/v1')
        chat = None
        try:
            chat = runner.start_chat(uuid.uuid4().hex[:16], {
                'tools':['run_checks','write_file'],
                'env_names':['GITHUB_PERSONAL_ACCESS_TOKEN','SONAR_TOKEN']})
            # Role JSON contains tool policy only, never credentials.
            role_file = 'from pathlib import Path; Path("/tmp/tooling-role.json").write_text(' + repr(json.dumps(roles)) + ')'
            for phase in ('fresh','restored'):
                with self.subTest(phase=phase):
                    if phase == 'restored':
                        chat.after_turn()
                        chat.resume()
                    runner._run('ssh',chat.container_name,'--','python','-c',role_file,timeout=15)
                    result = runner._run('ssh',chat.container_name,'--','python','-c',PROBE,
                                         timeout=180,allow_failure=True)
                    self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                    print(phase + ': ' + result.stdout.strip(),flush=True)
        finally:
            if chat:
                chat.close()
            runner.shutdown_worker_queue()
            runner.maintenance()


if __name__ == '__main__':
    unittest.main()
