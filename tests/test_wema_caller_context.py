import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from agent.wema_caller_context import hydrate, native_profile, account_snapshot, instructions, opening
from agent.wema_greeting import audio, cache_key
from deployment.wema.overlay import patch_caller_context

BUSINESS = 'a0c8cda2-3b46-4ee0-898c-48f9a4d3a444'


class ProfileTests(unittest.TestCase):
    def test_job_room_context_is_available_before_room_connects(self):
        context = {'customer_id': 'customer-one', 'phone_number': '08000000001', 'account_number': '0000000001'}
        ctx = NS(job=NS(metadata=json.dumps({'wema_context': {'customer_id': 'customer-one'}}),
                        room=NS(metadata=json.dumps({'wema_context': context}))),
                 room=NS(metadata='', remote_participants={}))
        data = hydrate(ctx, {'business_id': BUSINESS})
        self.assertEqual(data['wema_customer_id'], 'customer-one')
        self.assertEqual(data['wema_phone_number'], '08000000001')
        self.assertEqual(data['wema_account_number'], '0000000001')

    def test_operator_defaults_are_not_customer_context(self):
        with patch.dict('os.environ', {'WEMA_DEFAULT_CALLER_PHONE': '08000000009', 'WEMA_DEFAULT_CUSTOMER_ID': 'another-customer'}):
            data = hydrate(NS(), {'business_id': BUSINESS})
        self.assertNotIn('wema_customer_id', data)
        self.assertNotIn('wema_phone_number', data)

    def test_native_phone_fills_missing_profile_without_rebinding_customer(self):
        data = {'business_id': BUSINESS, 'wema_customer_id': 'customer-one'}
        self.assertFalse(native_profile(data, {'customerId': 'other', 'phoneNumber': '08000000002'}))
        self.assertTrue(native_profile(data, {'phoneNumber': '+2348000000001'}))
        self.assertEqual(data['wema_phone_number'], '08000000001')
        self.assertEqual(data['wema_customer_id'], 'customer-one')
        self.assertFalse(native_profile(data, {'phoneNumber': '0800'}))
        data['wema_phone_source'] = 'server_context'
        self.assertFalse(native_profile(data, {'phoneNumber': '08000000002'}))

    def test_accounts_are_owned_finite_and_preferred_by_available_ngn_balance(self):
        data = {'business_id': BUSINESS, 'wema_account_number': '9999999999'}
        reply = {'status': 'ok', 'data': {'accounts': [
            {'account_number': '0000000001', 'available_balance': '100', 'currency': 'NGN'},
            {'account_number': '0000000002', 'available_balance': '500', 'currency': 'NGN'},
            {'account_number': '0000000003', 'available_balance': 'NaN', 'currency': 'NGN'},
            {'account_number': '0000000004', 'available_balance': '900', 'currency': 'USD'}]}}
        self.assertTrue(account_snapshot(data, reply))
        self.assertEqual(data['wema_preferred_account'], '0000000002')
        self.assertEqual(len(data['wema_accounts']), 3)
        self.assertNotIn('wema_account_number', data)
        text = instructions('Original instructions', data)
        self.assertIn('0002', text)
        self.assertIn('USD', text)
        self.assertNotIn('0000000002', text)
        self.assertEqual(instructions(text, data), text)
        self.assertIn('Prepare the requested action before asking', text)

    def test_failed_preload_does_not_invent_balances(self):
        data = {'business_id': BUSINESS}
        self.assertFalse(account_snapshot(data, {'status': 'failed'}))
        self.assertNotIn('wema_accounts', data)
        self.assertEqual(opening({}, {'name': 'Saw'}), '')
        self.assertIn('Saw', opening(data, {'name': 'SAW'}))

    def test_each_call_keeps_its_own_sdk_selected_account_ahead_of_balance_default(self):
        first = {'business_id': BUSINESS, 'wema_account_number': '0000000001'}
        second = {'business_id': BUSINESS, 'wema_account_number': '0000000002'}
        reply = {'status': 'ok', 'data': {'accounts': [
            {'account_number': '0000000001', 'available_balance': '100', 'currency': 'NGN'},
            {'account_number': '0000000002', 'available_balance': '500', 'currency': 'NGN'}]}}
        account_snapshot(first, reply)
        account_snapshot(second, reply)
        self.assertEqual(first['wema_preferred_account'], '0000000001')
        self.assertEqual(second['wema_preferred_account'], '0000000002')

    def test_main_patch_removes_fallback_use_and_keeps_other_entrypoints(self):
        source = ('from agent.dynamic_tools import build_dynamic_http_tools\n'
            'def _with_session_facts(instructions, userdata):\n    return "legacy"\n'
            'def init():\n    _apply_callerd_defaults(userdata)\n'
            'def greet():\n    if enabled:\n'
            '        opening = _spoken_opening(agent_config)\n'
            '        if opening:\n            try:\n'
            '                session.say(opening, allow_interruptions=not _speaker_interrupt_active(user_data))\n'
            '            except Exception:\n                pass\n')
        result = patch_caller_context(source)
        self.assertNotIn('_apply_callerd_defaults(userdata)', result)
        self.assertIn('hydrate_wema_caller(ctx, userdata)', result)
        self.assertEqual(patch_caller_context(result), result)


class GreetingTests(unittest.IsolatedAsyncioTestCase):
    def engine(self):
        class Stream:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def __aiter__(self): return self.frames()
            async def frames(self):
                for _ in range(3):
                    yield NS(frame=NS(data=b'\x01\x00'*480, sample_rate=24000, num_channels=1))
        engine = NS(calls=0)
        def synthesize(text):
            engine.calls += 1
            return Stream()
        engine.synthesize = synthesize
        return engine

    async def test_completed_greeting_replays_identical_pcm_without_tts(self):
        engine = self.engine()
        with tempfile.TemporaryDirectory() as directory:
            kwargs = {'directory': Path(directory), 'frame_factory': lambda **kw: NS(**kw)}
            first = b''.join([bytes(frame.data) async for frame in audio(engine, 'Hello', 'voice-one', **kwargs)])
            second = b''.join([bytes(frame.data) async for frame in audio(engine, 'Hello', 'voice-one', **kwargs)])
            self.assertEqual(first, second)
            self.assertEqual(engine.calls, 1)

    async def test_interrupted_greeting_is_not_reused_as_a_complete_opening(self):
        engine = self.engine()
        with tempfile.TemporaryDirectory() as directory:
            stream = audio(engine, 'Hello', 'voice-one', directory=Path(directory), frame_factory=lambda **kw: NS(**kw))
            await anext(stream)
            await stream.aclose()
            self.assertFalse(list(Path(directory).iterdir()))

    async def test_corrupt_cache_falls_back_to_complete_synthesis(self):
        engine = self.engine()
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'voice-one.wav').write_bytes(b'broken')
            frames = [frame async for frame in audio(engine, 'Hello', 'voice-one', directory=Path(directory), frame_factory=lambda **kw: NS(**kw))]
            self.assertEqual(len(frames), 3)
            self.assertEqual(engine.calls, 1)

    def test_voice_and_seed_changes_cannot_reuse_other_greetings(self):
        data = {'business_id': BUSINESS, 'tts_voice_id': 'voice-one', 'tts_seed': '1'}
        key = cache_key('Hello', data, {})
        self.assertNotEqual(key, cache_key('Hello', dict(data, tts_voice_id='voice-two'), {}))
        self.assertNotEqual(key, cache_key('Hello', dict(data, tts_seed='2'), {}))
