import asyncio
import json
import unittest
import httpx
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agent.wema_passkey_bridge import (WemaPasskeyBridge, attach, TOPIC,
    hold_inactivity, inactivity_timeouts, conversation_instructions)
from deployment.wema.overlay import patch_main, patch_waiting_main, patch_inactivity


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

    async def test_preparation_clarification_does_not_restart_acknowledgement(self):
        await self.bridge.before('wema_prepare_airtime_purchase', {})
        await self.bridge.result('wema_prepare_airtime_purchase', {'status': 'blocked'}, {})
        await self.bridge.before('wema_prepare_airtime_purchase', {'source_account': 'selected'})
        await self.bridge.result('wema_prepare_airtime_purchase', {'status': 'prepared'}, {})
        await self.bridge.before('wema_execute_prepared', {'operation_id': 'op-1'})
        self.assertEqual(self.spoken, ['Alright, let me work on that now.'])

    async def test_inactivity_waits_for_work_and_native_approval(self):
        data = dict(self.bridge.userdata, _wema_passkey_bridge=self.bridge)
        self.assertFalse(hold_inactivity(data, self.session))
        await self.bridge.before('wema_get_balance', {})
        self.assertTrue(hold_inactivity(data, self.session))
        await self.bridge.result('wema_get_balance', {'status': 'ok'}, {})
        self.assertFalse(hold_inactivity(data, self.session))
        await self.prepare_and_start()
        self.assertTrue(hold_inactivity(data, self.session), 'Device approval is not caller inactivity')
        await self.bridge.close()
        self.assertFalse(hold_inactivity(data, self.session))
        self.session.agent_state = 'thinking'
        self.assertTrue(hold_inactivity(data, self.session))
        self.assertFalse(hold_inactivity({'business_id': 'other'}, self.session))

    async def test_progress_waits_ten_seconds_and_fast_results_cancel_it(self):
        sleep = asyncio.sleep
        gate = asyncio.Event()
        async def delayed(seconds):
            self.assertEqual(seconds, 10)
            await gate.wait()
        with patch('agent.wema_passkey_bridge.asyncio.sleep', side_effect=delayed):
            await self.bridge.before('wema_get_balance', {})
            await sleep(0)
            self.assertFalse(self.spoken)
            gate.set()
            await self.bridge.progress
            self.assertEqual(self.spoken, ["Thank you for your patience. I'm still working on your request."])
            await self.bridge.result('wema_get_balance', {'status': 'ok'}, {})
            gate.clear()
            await self.bridge.before('wema_get_balance', {})
            await sleep(0)
            await self.bridge.result('wema_get_balance', {'status': 'ok'}, {})
            gate.set()
            await sleep(0)
            self.assertEqual(len(self.spoken), 1, 'Completed work must not emit a late progress message')

    async def test_bank_request_holds_inactivity_until_response(self):
        entered, release = asyncio.Event(), asyncio.Event()
        client_type = httpx.AsyncClient
        async def bank(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={'status': 'unknown'})
        def client(**kwargs):
            return client_type(transport=httpx.MockTransport(bank), **kwargs)
        data = dict(self.bridge.userdata, _wema_passkey_bridge=self.bridge)
        with patch('agent.wema_passkey_bridge.httpx.AsyncClient', side_effect=client):
            request = asyncio.create_task(self.bridge.post('/v1/tools/wema_execute_prepared', {'operation_id': 'op-1'}))
            await entered.wait()
            self.assertTrue(hold_inactivity(data, self.session))
            self.assertEqual(len(self.spoken), 1)
            release.set()
            self.assertEqual((await request)['status'], 'unknown')
        self.assertFalse(hold_inactivity(data, self.session))
        self.assertIsNone(self.bridge.progress)

    def test_wema_patience_and_model_feedback_have_one_owner(self):
        data = self.bridge.userdata
        self.assertEqual(inactivity_timeouts(data, 10, 15), (10, 30))
        self.assertEqual(inactivity_timeouts(data, 45, 60), (45, 60))
        self.assertEqual(inactivity_timeouts({}, 10, 15), (10, 15))
        self.assertIn('Do not repeat those lines', conversation_instructions('Original prompt', data))
        self.assertEqual(conversation_instructions('Original prompt', {}), 'Original prompt')

    async def test_dev_airtime_simulation_after_matching_proof_never_submits_money(self):
        client_type = httpx.AsyncClient
        original_post = self.bridge.flow.post_json
        outcomes = []
        async def bank(request):
            reply = await original_post(request.url.path, json.loads(request.content))
            if request.url.path.endswith('wema_execute_prepared'):
                reply = {'status': 'unknown', 'message': 'Bank outcome unconfirmed'}
            return httpx.Response(200, json=reply)
        def client(**kwargs):
            return client_type(transport=httpx.MockTransport(bank), **kwargs)
        original_outcome = self.bridge.outcome
        async def outcome(text, data):
            outcomes.append(data)
            await original_outcome(text, data)
        self.bridge.flow.post_json = self.bridge.post
        self.bridge.flow.on_outcome = outcome
        with patch.dict('os.environ', {'WEMA_DEV_AIRTIME_DEMO': '1'}), patch('agent.wema_passkey_bridge.httpx.AsyncClient', side_effect=client):
            await self.prepare_and_start()
            ceremony = self.packets[0][0]
            packet = SimpleNamespace(topic=TOPIC, participant=self.caller, data=json.dumps({
                'type': 'fido2_proof', 'authenticationId': ceremony['authenticationId'],
                'correlationId': ceremony['correlationId'], 'proof': {'id': 'device-credential'}}).encode())
            self.bridge.on_data(packet)
            await asyncio.gather(*self.bridge.tasks)
        self.assertEqual(self.spoken[-1], 'Your airtime has been bought successfully.')
        self.assertTrue(outcomes[0]['reply']['data']['demo'])
        self.assertFalse(outcomes[0]['reply']['data']['bank_submission'])
        self.assertEqual(sum(path.endswith('wema_execute_prepared') for path, body in self.posts), 0)

    async def test_demo_is_off_by_default_and_does_not_mask_cancel_or_rejection(self):
        for enabled, workflow, status, bank_status in [
                ('0','airtime','verified','unknown'), ('0','transfer','verified','unknown'),
                ('1','airtime','cancelled','unknown'), ('1','airtime','rejected','failed')]:
            self.bridge.approved_workflow = workflow
            with patch.dict('os.environ', {'WEMA_DEV_AIRTIME_DEMO': enabled}):
                await self.bridge.outcome('Actual outcome', {'status': status, 'reply': {'status': bank_status}})
            self.assertEqual(self.spoken[-1], 'Actual outcome')

    async def test_data_and_transfer_demo_require_device_proof_and_do_not_submit_to_bank(self):
        client_type = httpx.AsyncClient
        original_post = self.bridge.flow.post_json
        async def bank(request):
            self.assertTrue(request.url.path.endswith('/begin'), 'Only approval setup may reach the bank in demo mode')
            return httpx.Response(200, json=await original_post(request.url.path, json.loads(request.content)))
        def client(**kwargs):
            return client_type(transport=httpx.MockTransport(bank), **kwargs)
        self.bridge.flow.post_json = self.bridge.post
        with patch.dict('os.environ', {'WEMA_DEV_TRANSACTION_DEMO': '1'}), patch('agent.wema_passkey_bridge.httpx.AsyncClient', side_effect=client):
            for workflow in ['data', 'transfer']:
                self.packets.clear()
                operation = 'op-'+workflow
                name = 'wema_prepare_data_purchase' if workflow == 'data' else 'wema_prepare_transfer'
                await self.bridge.result(name, {'status': 'prepared', 'data': {'operation_id': operation}}, {})
                reason = 'transaction_executor_not_configured' if workflow == 'data' else 'passkey_required'
                result = await self.bridge.result('wema_execute_prepared', {'status': 'blocked',
                    'data': {'operation_id': operation, 'reason': reason}}, {'operation_id': operation})
                self.assertEqual(result['status'], 'ceremony_started')
                ceremony = self.packets[0][0]
                self.assertEqual(ceremony['feature'], 'Airtime' if workflow == 'data' else 'Transfer')
                await self.bridge.flow.receive(json.dumps({'type': 'fido2_proof',
                    'authenticationId': ceremony['authenticationId'], 'correlationId': ceremony['correlationId'],
                    'proof': {'id': 'device-credential'}}).encode())
                self.assertTrue(self.packets[-1][0]['accepted'])
                self.assertIn('successfully', self.spoken[-1])

    async def test_native_context_updates_phone_and_preloads_one_customer_snapshot(self):
        updates = []
        agent = SimpleNamespace(instructions='Original instructions', update_instructions=lambda text: updates.append(text))
        self.session.current_agent = agent
        self.bridge.preload_enabled = True
        async def post(path, body, **kwargs):
            self.assertEqual(path, '/v1/tools/wema_get_balance')
            self.assertTrue(kwargs['silent'])
            return {'status': 'ok', 'data': {'accounts': [
                {'account_number': '0000000001', 'available_balance': '500', 'currency': 'NGN'}]}}
        self.bridge.post = post
        packet = SimpleNamespace(topic=TOPIC, participant=self.caller, data=json.dumps({
            'type': 'session_context', 'phoneNumber': '08000000001'}).encode())
        self.bridge.on_data(packet)
        await asyncio.gather(*self.bridge.tasks)
        self.assertEqual(self.bridge.userdata['wema_phone_number'], '08000000001')
        self.assertEqual(self.bridge.userdata['wema_preferred_account'], '0000000001')
        self.assertTrue(any('08000000001' in text for text in updates))
        self.assertFalse(self.spoken, 'Preloading must not speak over the opening')

    async def test_prepare_defaults_to_preloaded_ngn_account_without_overriding_caller_selection(self):
        self.bridge.userdata['wema_preferred_account'] = '0000000001'
        args = {'amount': '500'}
        await self.bridge.before('wema_prepare_airtime_purchase', args)
        self.assertEqual(args['source_account'], '0000000001')
        await self.bridge.result('wema_prepare_airtime_purchase', {'status': 'prepared'}, args)
        explicit = {'amount': '500', 'source_account': '0000000002'}
        await self.bridge.before('wema_prepare_airtime_purchase', explicit)
        self.assertEqual(explicit['source_account'], '0000000002')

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
    def test_waiting_flow_patches_only_existing_inactivity_and_prompt_anchors(self):
        source = 'from agent.dynamic_tools import build_dynamic_http_tools\n'
        source += 'async def entrypoint():\n    if english:\n'
        source += '        session = _build_session_for_language(\n            instructions=instructions,\n        )\n'
        source += '    else:\n        session = _build_session_for_language(\n            instructions=instructions,\n        )\n'
        result = patch_waiting_main(source)
        self.assertEqual(result.count('instructions = wema_conversation_instructions('), 2)
        self.assertEqual(patch_waiting_main(result), result)
        features = ('logger = logging.getLogger(__name__)\n'
            'def watch():\n'
            '    # The quiet clock must NOT run while the agent holds the floor.\n'
            '    async def loop():\n        while True:\n'
            '            if state["agent_speaking"] or state["tools_in_flight"] > 0:\n'
            '                continue\n')
        result = patch_inactivity(features)
        self.assertIn('if hold_inactivity(userdata, session):', result)
        self.assertEqual(patch_inactivity(result), result)
        with self.assertRaises(ValueError): patch_inactivity('unrecognized worker')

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
