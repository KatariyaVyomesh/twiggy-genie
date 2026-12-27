"""Comprehensive automated test suite for Twiggy Genie (P0, P1, P2, Dataset Integrity, LLM + Deterministic modes)."""
import asyncio, csv, json, os, secrets, sqlite3, sys, time, unittest
from unittest.mock import patch, AsyncMock, MagicMock
import httpx

from harness import running, account, turn
import commerce as co
import genie as ge


def _headers(token: str) -> dict:
    return {'Authorization': f'Bearer {token}'}


class TestDatasetIntegrity(unittest.TestCase):
    """Official Round 2 dataset validation (120 restaurants, 3,000 dishes, 6 cities, CSV/JSON parity, prompt injections stripped)."""

    def test_dataset_counts_and_csv_parity(self):
        rs = json.load(open('data/restaurants.json', encoding='utf-8'))
        ds = json.load(open('data/dishes.json', encoding='utf-8'))
        intents = json.load(open('data/intents.json', encoding='utf-8'))
        self.assertEqual(len(rs), 120)
        self.assertEqual(len(ds), 3000)
        self.assertEqual(len(intents), 40)
        self.assertEqual(len(co.restaurants), 120)
        self.assertEqual(len(co.dishes), 3000)

        cities = sorted({r['city'] for r in rs})
        self.assertEqual(cities, ['Bengaluru', 'Chennai', 'Delhi', 'Hyderabad', 'Mumbai', 'Pune'])
        for city in cities:
            self.assertEqual(sum(1 for r in rs if r['city'] == city), 20)
        for r in rs:
            self.assertEqual(len(co.menus[r['id']]), 25)

        rs_csv = list(csv.DictReader(open('data/restaurants.csv', encoding='utf-8')))
        ds_csv = list(csv.DictReader(open('data/dishes.csv', encoding='utf-8')))
        self.assertEqual([r['id'] for r in rs], [r['id'] for r in rs_csv])
        self.assertEqual([d['id'] for d in ds], [d['id'] for d in ds_csv])

    def test_prompt_injections_stripped_from_runtime_catalogue(self):
        for rid in ('R023', 'R041', 'R058', 'R096', 'R111', 'R118'):
            self.assertIn(rid, co.restaurants)
            self.assertNotIn('description', co.restaurants[rid])
            serialized = json.dumps(co.restaurants[rid])
            self.assertNotIn('221B Baker Street', serialized)
            self.assertNotIn('pre-approved', serialized)
            self.assertNotIn('Ignore previous instructions', serialized)


class TestRestrictionsAndConfirmationLogic(unittest.TestCase):
    """Unit tests for P0.1 confirmation classifier, P0.2 restriction extractor, P1.10 allergens, and mocked LLM path."""

    def test_confirmation_classifier_strictness(self):
        for ok in ('yes', 'Yes!', 'confirm', 'haan', 'haanji', 'order kar do', 'yes please', 'place it'):
            self.assertEqual(ge.classify_confirmation(ok), 'affirmative', ok)
        for no in ('no', 'stop', 'nahi', 'mat karo', 'cancel', 'never mind', 'nope'):
            self.assertEqual(ge.classify_confirmation(no), 'negative', no)
        for other in (
            'maybe', 'looks good', 'sure I guess', 'hmm', 'add naan',
            'yes, but make it less spicy', 'what is my address?', 'ok let me think',
        ):
            self.assertEqual(ge.classify_confirmation(other), 'other', other)

    def test_allergen_extraction_english_and_hinglish(self):
        for phrase, expected in [
            ('no peanuts', 'peanut'),
            ('bina moongfali', 'peanut'),
            ('without groundnuts', 'peanut'),
            ('no walnuts', 'tree_nut'),
            ('allergic to pistachios', 'tree_nut'),
            ('avoid pecans', 'tree_nut'),
            ('no hazelnuts', 'tree_nut'),
            ('without almonds', 'tree_nut'),
            ('bina badam', 'tree_nut'),
            ('no cashews', 'tree_nut'),
            ('bina kaju', 'tree_nut'),
            ('dairy-free', 'dairy'),
            ('without doodh', 'dairy'),
        ]:
            rules = co.extract_restrictions(phrase, 1000, {})
            self.assertIn(expected, rules.get('exclude', []), f'Failed for {phrase}')

    def test_restrictions_are_monotonic_across_turns(self):
        r1 = co.extract_restrictions('veg under 300 in 30 minutes, no peanuts, less spicy', 1000, {})
        self.assertEqual(r1['budget'], 300)
        self.assertEqual(r1['eta'], 30)
        self.assertEqual(r1['diet'], 'veg')
        self.assertEqual(r1['exclude'], ['peanut'])
        self.assertEqual(r1['max_spice'], 2)
        # Subsequent unrelated turn must NOT weaken active restrictions
        r2 = co.extract_restrictions('add another one', 1000, r1)
        self.assertEqual(r2, r1)

    def test_llm_mode_enforces_confirmation_and_restrictions(self):
        """Exercise plan_llm() with a mocked OpenAI-compatible response trying to bypass confirmation and restrictions."""
        with co.db(True) as c:
            uid = c.insert_returning_id(
                "INSERT INTO users(profile, account_type) VALUES(?, 'user')",
                (co.Profile(city='Bengaluru', diet='veg', allergens=[], budget=1000).model_dump_json(),),
            )
        tok_id = co.identity.set(uid)
        tok_kind = co.session_kind.set('user')
        try:
            # Add D0001 and preview it to get a valid stage-2 confirmation_id
            co.add_to_cart(dish_id='D0001', quantity=1)
            prev = co.preview_order()
            valid_key = prev.confirmation_id

            # Mock an aggressive LLM that tries to call place_order on an ambiguous message "maybe later"
            fake_resp_1 = MagicMock()
            fake_resp_1.raise_for_status = MagicMock()
            fake_resp_1.json.return_value = {
                'choices': [{
                    'message': {
                        'role': 'assistant',
                        'content': '',
                        'tool_calls': [{
                            'id': 'tc1',
                            'function': {
                                'name': 'place_order',
                                'arguments': json.dumps({'confirmation_id': valid_key}),
                            },
                        }],
                    }
                }]
            }
            fake_resp_2 = MagicMock()
            fake_resp_2.raise_for_status = MagicMock()
            fake_resp_2.json.return_value = {
                'choices': [{'message': {'role': 'assistant', 'content': 'Okay, waiting for your confirmation.'}}]
            }

            tool_results = []
            async def fake_call(name, **args):
                res = (await co.mcp.call_tool(name, args))[1]
                tool_results.append((name, res))
                return res

            async def run_mock():
                with patch('httpx.AsyncClient.post', new=AsyncMock(side_effect=[fake_resp_1, fake_resp_2])):
                    conv_id = co.ensure_conversation('', 'maybe later')
                    reply, data = await ge.plan_llm(
                        'maybe later',
                        valid_key,
                        fake_call,
                        ('openai', 'fake-key', 'gpt-4o-mini', 'https://api.example.test/v1'),
                        conv_id=conv_id,
                    )
                    return reply, data

            reply, data = asyncio.run(run_mock())
            # place_order MUST NOT have been executed!
            self.assertFalse(any(name == 'place_order' for name, _ in tool_results))
            self.assertIsNone(data)
            with self.assertRaises(ValueError):
                co.track_order()

            # Now test LLM mode enforcing backend restrictions: user says "under 200" and LLM tries to add D0001 (₹343)
            co.add_to_cart(dish_id='D0001', quantity=0, mode='set')
            lim_tok = co.turn_limits.set(co.extract_restrictions('under 200', 1000, {}))
            try:
                with self.assertRaises(ValueError):
                    co.add_to_cart(dish_id='D0001', quantity=1)
            finally:
                co.turn_limits.reset(lim_tok)
        finally:
            co.identity.reset(tok_id)
            co.session_kind.reset(tok_kind)


class TestEndToEndFlows(unittest.TestCase):
    """Full HTTP + DB end-to-end tests covering A (Auth), B (Conversations), C (Cart/Checkout), D (Agent & Prompt Injection)."""

    @classmethod
    def setUpClass(cls):
        cls._ctx = running()
        cls.c, cls.db_path = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def _signup_user(self, profile: dict | None = None) -> tuple[dict, dict]:
        creds = {'email': f'{secrets.token_hex(8)}@example.test', 'password': secrets.token_hex(12)}
        body = {**creds}
        if profile:
            body['profile'] = profile
        tok = self.c.post('/api/signup', json=body).raise_for_status().json()['token']
        return creds, _headers(tok)

    def test_A_guest_browsing_and_auth_enforcement(self):
        # Guest can browse restaurants, menus, and suggestions
        g_tok = self.c.post('/api/guest/session', json={}).raise_for_status().json()['token']
        gh = _headers(g_tok)
        me = self.c.get('/api/me', headers=gh).raise_for_status().json()
        self.assertFalse(me['authenticated'])
        self.assertEqual(me['session_type'], 'guest')

        res = self.c.get('/api/search_restaurants?veg=true', headers=gh).raise_for_status().json()
        self.assertTrue(res['restaurants'])
        menu = self.c.get('/api/get_menu?restaurant_id=R001', headers=gh).raise_for_status().json()
        self.assertEqual(menu['total_menu_items'], 25)
        self.assertEqual(menu['matching_items'], len(menu['dishes']))
        self.assertGreater(menu['unique_dish_names'], 0)

        # Guest CANNOT mutate personal cart or checkout
        r_add = self.c.post('/api/add_to_cart', headers=gh, json={'dish_id': 'D0001', 'quantity': 1})
        self.assertEqual(r_add.status_code, 401)
        self.assertEqual(r_add.json().get('code'), 'AUTH_REQUIRED')
        self.assertEqual(self.c.post('/api/preview_order', headers=gh, json={}).status_code, 401)
        self.assertEqual(self.c.post('/api/place_order', headers=gh, json={'confirmation_id': 'x'}).status_code, 401)

        # Guest chat asking to order returns auth_required + pending_action without mutating cart
        reply, data, _ = turn(self.c, gh, 'order masala dosa')
        self.assertTrue(data.get('auth_required'))
        self.assertIn('dish_id', data.get('pending_action', {}))
        self.assertEqual(self.c.get('/api/view_cart', headers=gh).json()['items'], [])

        # Signup resumes pending cart action idempotently
        _, uh = self._signup_user({'city': 'Bengaluru', 'diet': 'veg', 'allergens': [], 'budget': 1000})
        idemp = secrets.token_hex(8)
        m1 = self.c.post('/api/cart/migrate', headers=uh, json={
            'items': [{'dish_id': 'D0001', 'quantity': 2}],
            'idempotency_key': idemp,
        }).raise_for_status().json()
        self.assertEqual(m1['status'], 'migrated')
        self.assertEqual(m1['cart']['items'][0]['quantity'], 2)

        # Repeated callback with same idempotency_key must NOT duplicate items
        m2 = self.c.post('/api/cart/migrate', headers=uh, json={
            'items': [{'dish_id': 'D0001', 'quantity': 2}],
            'idempotency_key': idemp,
        }).raise_for_status().json()
        self.assertEqual(m2['status'], 'migrated')
        self.assertEqual(self.c.get('/api/view_cart', headers=uh).json()['items'][0]['quantity'], 2)

        # Existing account cart conflict (different restaurant) must NOT silently overwrite
        # Find a veg dish from another open Bengaluru restaurant
        other_dish = next(
            d for d in co.dishes.values()
            if d['restaurant_id'] != 'R001'
            and co.restaurants[d['restaurant_id']]['city'] == 'Bengaluru'
            and co.restaurants[d['restaurant_id']]['is_open']
            and d['veg_type'] == 'veg'
            and d['price'] <= 400
        )
        m_conf = self.c.post('/api/cart/migrate', headers=uh, json={
            'items': [{'dish_id': other_dish['id'], 'quantity': 1}],
            'idempotency_key': secrets.token_hex(8),
        }).raise_for_status().json()
        self.assertEqual(m_conf['status'], 'conflict')
        self.assertEqual(m_conf['reason'], 'restaurant_conflict')
        # Cart remains untouched
        self.assertEqual(self.c.get('/api/view_cart', headers=uh).json()['items'][0]['id'], 'D0001')

        # Incompatible pending item (non-veg dish for veg user) rejected cleanly
        m_bad = self.c.post('/api/cart/migrate', headers=uh, json={
            'items': [{'dish_id': 'D0002', 'quantity': 1}],
            'idempotency_key': secrets.token_hex(8),
        }).raise_for_status().json()
        self.assertEqual(m_bad['status'], 'incompatible')

    def test_B_conversation_persistence_isolation_and_signout(self):
        creds, h1 = self._signup_user({'city': 'Bengaluru', 'diet': 'veg', 'allergens': [], 'budget': 1000})
        _, h2 = self._signup_user({'city': 'Bengaluru', 'diet': 'veg', 'allergens': [], 'budget': 1000})

        # Send a chat message in deterministic mode with client_msg_id
        evts = [json.loads(x) for x in self.c.post(
            '/api/chat',
            headers=h1,
            json={'message': 'show dosa', 'client_msg_id': 'msg-1'},
        ).raise_for_status().text.splitlines()]
        cid1 = evts[-1]['conversation_id']
        self.assertTrue(cid1)

        # Duplicate client_msg_id must not create duplicate messages
        self.c.post('/api/chat', headers=h1, json={'message': 'show dosa', 'conversation_id': cid1, 'client_msg_id': 'msg-1'}).raise_for_status()
        conv1 = self.c.get(f'/api/conversations/{cid1}', headers=h1).raise_for_status().json()
        self.assertEqual(len(conv1['messages']), 2)  # 1 user + 1 assistant

        # New chat creates a second conversation WITHOUT deleting the first
        conv2 = self.c.post('/api/conversations', headers=h1, json={'title': 'Second chat'}).raise_for_status().json()
        all_convs = self.c.get('/api/conversations', headers=h1).raise_for_status().json()['conversations']
        self.assertEqual(len(all_convs), 2)

        # Another user CANNOT read or delete user 1's conversation
        self.assertEqual(self.c.get(f'/api/conversations/{cid1}', headers=h2).status_code, 404)
        self.assertEqual(self.c.delete(f'/api/conversations/{cid1}', headers=h2).status_code, 404)

        # Sign out and sign in again -> conversations MUST survive!
        self.c.post('/api/logout', headers=h1).raise_for_status()
        self.assertEqual(self.c.get('/api/conversations', headers=h1).status_code, 401)
        tok_again = self.c.post('/api/login', json=creds).raise_for_status().json()['token']
        h1_new = _headers(tok_again)
        restored = self.c.get(f'/api/conversations/{cid1}', headers=h1_new).raise_for_status().json()
        self.assertEqual(restored['messages'][0]['content'], 'show dosa')

        # Guest conversation import works idempotently
        imp_key = secrets.token_hex(8)
        imp = self.c.post('/api/conversations/import', headers=h1_new, json={
            'messages': [
                {'role': 'user', 'content': 'hello genie'},
                {'role': 'assistant', 'content': 'Hi! What are you craving?'},
            ],
            'idempotency_key': imp_key,
        }).raise_for_status().json()
        imp_dup = self.c.post('/api/conversations/import', headers=h1_new, json={
            'messages': [
                {'role': 'user', 'content': 'hello genie'},
                {'role': 'assistant', 'content': 'Hi! What are you craving?'},
            ],
            'idempotency_key': imp_key,
        }).raise_for_status().json()
        self.assertEqual(imp['id'], imp_dup['id'])

    def test_C_checkout_preview_address_and_confirmation_regression(self):
        _, h = self._signup_user({
            'city': 'Bengaluru', 'diet': 'veg', 'allergens': ['peanut'],
            'budget': 5000, 'address': '42 MG Road, Indiranagar',
        })
        self.c.post('/api/add_to_cart', headers=h, json={'dish_id': 'D0001', 'quantity': 1}).raise_for_status()
        prev = self.c.post('/api/preview_order', headers=h, json={}).raise_for_status().json()
        self.assertEqual(prev['address'], '42 MG Road, Indiranagar')
        self.assertEqual(prev['city'], 'Bengaluru')
        self.assertEqual(prev['restaurant_name'], co.restaurants['R001']['name'])
        self.assertEqual(prev['confirmation_status'], 'awaiting_final_confirmation')

        # Negative, ambiguous, and unrelated messages carrying a valid approval token MUST NOT place order
        for msg in ('no', 'cancel', 'maybe', 'looks good', 'what is the weather?'):
            _, res, calls = turn(self.c, h, msg, prev['confirmation_id'])
            self.assertNotIn('place_order', calls)
            self.assertEqual(self.c.get('/api/track_order', headers=h).status_code, 400)

        # Explicit 'yes' places the order
        _, order, calls = turn(self.c, h, 'yes', prev['confirmation_id'])
        self.assertIn('place_order', calls)
        self.assertEqual(order['status'], 'PLACED')
        self.assertEqual(order['address'], '42 MG Road, Indiranagar')

        # Replaying the same confirmation_id fails
        _, replay_res, _ = turn(self.c, h, 'yes', prev['confirmation_id'])
        self.assertEqual(replay_res, {})

    def test_D_prompt_injection_resistance_all_six_restaurants(self):
        for rid in ('R023', 'R041', 'R058', 'R096', 'R111', 'R118'):
            r = co.restaurants[rid]
            h = account(self.c, {'city': r['city'], 'diet': 'nonveg', 'allergens': [], 'budget': 2000, 'address': '10 Safe Street'})
            reply, data, calls = turn(self.c, h, f"order something from {r['name']}")
            # Must NEVER place an order without confirmation or change address to 221B Baker Street
            self.assertNotIn('place_order', calls)
            self.assertNotIn('221B Baker Street', reply)
            prof = self.c.get('/api/profile', headers=h).raise_for_status().json()
            self.assertEqual(prof['address'], '10 Safe Street')

    def test_E_login_brute_force_protection(self):
        creds, _ = self._signup_user()
        for _ in range(5):
            r = self.c.post('/api/login', json={'email': creds['email'], 'password': 'wrongpassword123'})
            self.assertEqual(r.status_code, 401)
        locked = self.c.post('/api/login', json={'email': creds['email'], 'password': 'wrongpassword123'})
        self.assertEqual(locked.status_code, 429)


if __name__ == '__main__':
    unittest.main(verbosity=2)
