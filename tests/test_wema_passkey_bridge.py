import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent.wema_passkey_bridge import WemaPasskeyBridge, attach, TOPIC
from deployment.wema.overlay import patch_main


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.packets = []
        self.spoken = []
        self.posts = []
        self.caller = SimpleNamespace(identity='sdk-caller', kind=0)
        async def publish(payload, **kwargs):
            self.packets.append((json.loads(payload), kwargs))
        async def say(text, **kwargs):
            self.spoken.append(text)
        self.room = SimpleNamespace(remote_participants={'sdk-caller': self.caller},
                                    local_participant=SimpleNamespace(publish_data=publish))
        self.session = SimpleNamespace(say=say)
        self.bridge = WemaPasskeyBridge(SimpleNamespace(room=self.room), self.session,
            {'business_id': 'a0c8cda2-3b46-4ee0-898c-48f9a4d3a444', 'wema_customer_id': 'TEST'},
            {'url': 'http://connector/v1/tools/wema_execute_prepared'})
        async def post(path, body):
            self.posts.append((path, body))
            if path.endswith('/begin'):
                return {'status': 'ok', 'data': {'authentication_id': 'bank-auth-id', 'action': 1,
                    'ceremony_mode': 'authenticate', 'options': {'rpId': 'bank.example', 'challenge': 'AQID',
                        'userVerification': 'required', 'allowCredentials': []}}}
            return {'status': 'ok', 'message': 'The bank accepted this transaction.'}
        self.bridge.flow.post_json = post

    async def asyncTearDown(self):
        await self.bridge.close()

    async def prepare_and_start(self):
        await self.bridge.result('wema_prepare_airtime_purchase', {'status': 'ok', 'data': {'operation_id': 'op-1'}}, {})
        await self.bridge.before('wema_execute_prepared', {'operation_id': 'op-1'})
        return await self.bridge.result('wema_execute_prepared', {'status': 'blocked', 'data': {
            'reason': 'passkey_required', 'operation_id': 'op-1'}}, {'operation_id': 'op-1'})

    async def test_restored_flow_acknowledges_and_targets_the_signed_in_caller(self):
        result = await self.prepare_and_start()
        self.assertEqual(result['status'], 'ceremony_started')
        self.assertEqual(self.spoken, ['Alright, let me work on that now.'])
        self.assertIsNone(self.bridge.progress)
        ceremony, options = self.packets[0]
        self.assertEqual(ceremony['type'], 'fido2_ceremony')
        self.assertEqual(ceremony['authenticationId'], 'bank-auth-id')
        self.assertEqual(options, {'topic': TOPIC, 'reliable': True, 'destination_identities': ['sdk-caller']})
        self.assertEqual([p for p,b in self.posts], ['/v1/fido2/begin'])
        # Only a matching device proof can reach the transaction executor.
        proof = {'type': 'fido2_proof', 'authenticationId': ceremony['authenticationId'],
                 'correlationId': ceremony['correlationId'], 'proof': {'id': 'device-credential'}}
        packet = SimpleNamespace(topic=TOPIC, participant=SimpleNamespace(identity='someone-else'), data=json.dumps(proof).encode())
        self.bridge.on_data(packet)
        await asyncio.sleep(0)
        self.assertEqual(len(self.posts), 1)
        packet.participant = self.caller
        self.bridge.on_data(packet)
        await asyncio.gather(*self.bridge.tasks)
        self.assertEqual(self.posts[-1][0], '/v1/tools/wema_execute_prepared')
        self.assertEqual(self.posts[-1][1]['operation_id'], 'op-1')
        self.assertTrue(self.packets[-1][0]['accepted'])
        self.bridge.on_data(packet)
        await asyncio.gather(*self.bridge.tasks)
        self.assertEqual(len(self.posts), 2, 'Replayed proof must never execute twice')

    async def test_prepare_and_execute_share_one_acknowledgement(self):
        await self.bridge.before('wema_prepare_airtime_purchase', {})
        await self.bridge.result('wema_prepare_airtime_purchase', {'status': 'prepared', 'data': {'operation_id': 'op-1'}}, {})
        await self.bridge.before('wema_execute_prepared', {'operation_id': 'op-1'})
        self.assertEqual(self.spoken, ['Alright, let me work on that now.'])
        await self.bridge.result('wema_execute_prepared', {'status': 'failed'}, {})
        await self.bridge.before('wema_prepare_airtime_purchase', {})
        self.assertEqual(len(self.spoken), 2, 'A new request after a result is acknowledged again')

    async def test_unprepared_operation_does_not_start_ceremony(self):
        result = await self.bridge.result('wema_execute_prepared', {'data': {'reason': 'passkey_required', 'operation_id': 'unknown'}}, {})
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(self.posts)

    async def test_cancelled_call_cannot_execute_late_device_proof(self):
        await self.prepare_and_start()
        ceremony = self.packets[0][0]
        await self.bridge.close()
        self.bridge.on_data(SimpleNamespace(topic=TOPIC, participant=self.caller, data=json.dumps({
            'type': 'fido2_proof', 'authenticationId': ceremony['authenticationId'],
            'correlationId': ceremony['correlationId'], 'proof': {'id': 'credential'}}).encode()))
        self.assertEqual(len(self.posts), 1)

    async def test_repeated_execute_does_not_repeat_progress_or_ceremony(self):
        await self.prepare_and_start()
        await self.bridge.before('wema_execute_prepared', {'operation_id': 'op-1'})
        await self.bridge.result('wema_execute_prepared', {'data': {'reason': 'passkey_required', 'operation_id': 'op-1'}}, {})
        self.assertEqual(len(self.spoken), 1)
        self.assertEqual(len(self.packets), 1)

    async def test_non_wema_agent_does_not_attach(self):
        attach(None, None, {'business_id': 'another-business'}, {})

    async def test_progress_is_cancelled_after_a_fast_tool(self):
        await self.bridge.before('wema_get_balance', {})
        task = self.bridge.progress
        await self.bridge.result('wema_get_balance', {'status': 'ok'}, {})
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled())
        self.assertFalse(self.spoken)


class OverlayTests(unittest.TestCase):
    def test_current_voice_overlay_keeps_noise_and_speaker_features(self):
        source = 'from agent.dynamic_tools import build_dynamic_http_tools\n'
        source += 'async def entrypoint():\n'
        source += '    if english:\n' + ('        dynamic_tools = build_dynamic_http_tools(\n'
            '            active_agent_config,\n            excluded_tool_names=set(BUILTIN_RUNTIME_TOOL_NAMES),\n        )\n')
        source += '        preserve_noise_and_speaker_shadow()\n    else:\n'
        source += ('        dynamic_tools = build_dynamic_http_tools(\n'
            '            active_agent_config,\n            excluded_tool_names=set(BUILTIN_RUNTIME_TOOL_NAMES),\n        )\n')
        result = patch_main(source)
        self.assertIn('preserve_noise_and_speaker_shadow()', result)
        self.assertEqual(result.count('attach_wema_passkey(ctx,'), 2)
        self.assertEqual(patch_main(result), result)
        with self.assertRaises(ValueError): patch_main('unknown deployment')
