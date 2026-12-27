"""Twiggy commerce engine: catalogue, guardrails, MCP tools, cart/order transactions, and conversation persistence.
All prices are integer INR. Each mutation executes inside an atomic database transaction."""
from datetime import datetime
import hashlib, json, math, os, re, secrets, time
from contextvars import ContextVar
from pathlib import Path
from typing import Literal, Annotated
from pydantic import BaseModel, Field, ConfigDict, model_validator, field_validator
from mcp.server.fastmcp import FastMCP
from db_layer import (
    db, init_db, sync_start, IntegrityConflict, IST, now_ist_iso,
    dbpath, get_storage_backend,
)

# Configurable travel speed for delivery ETA = dish prep_minutes + travel(restaurant, user)
TRAVEL_SPEED_KMH = max(5.0, float(os.getenv('TRAVEL_SPEED_KMH', '20')))

centres = dict(
    Bengaluru=(12.9716, 77.5946),
    Mumbai=(19.076, 72.8777),
    Delhi=(28.6139, 77.209),
    Hyderabad=(17.385, 78.4867),
    Chennai=(13.0827, 80.2707),
    Pune=(18.5204, 73.8567),
)

BASE_DIR = Path(__file__).resolve().parent

def _load_catalogue(file: str) -> dict:
    with open(BASE_DIR / 'data' / f'{file}.json', encoding='utf-8') as f:
        return {x['id']: x for x in json.load(f)}

restaurants, dishes = _load_catalogue('restaurants'), _load_catalogue('dishes')
# Strip untrusted restaurant descriptions at load time so prompt injections never enter tool outputs or LLM context.
for _r in restaurants.values():
    _r.pop('description', None)

menus = {k: [d for d in dishes.values() if d['restaurant_id'] == k] for k in restaurants}
_restaurant_by_name = {r['name'].lower(): k for k, r in restaurants.items()}

Diet = Literal['veg', 'jain', 'eggetarian', 'nonveg']
Allergen = Literal['egg', 'soy', 'gluten', 'peanut', 'tree_nut', 'dairy', 'shellfish']
Amount = Annotated[int, Field(ge=0, le=100000)]

DIET_RANK = {'nonveg': 0, 'eggetarian': 1, 'veg': 2, 'jain': 3}

DIET_ALIASES = {
    'veg': 'veg', 'vegetarian': 'veg', 'pure veg': 'veg', 'shakahari': 'veg',
    'jain': 'jain', 'jain-friendly': 'jain', 'jain_friendly': 'jain',
    'eggetarian': 'eggetarian', 'egg': 'eggetarian', 'eggeterian': 'eggetarian',
    'nonveg': 'nonveg', 'non-veg': 'nonveg', 'non_veg': 'nonveg', 'non veg': 'nonveg',
    'non-vegetarian': 'nonveg', 'all': 'nonveg',
}

ALLERGEN_SYNONYMS: dict[str, list[str]] = {
    'peanut': [
        'peanut', 'peanuts', 'groundnut', 'groundnuts', 'moongfali', 'mungfali',
        'singdana', 'shengdana',
    ],
    'tree_nut': [
        'tree_nut', 'tree nut', 'tree nuts', 'tree-nut', 'treenut', 'nuts', 'nut',
        'walnut', 'walnuts', 'akhrot',
        'pistachio', 'pistachios', 'pista',
        'pecan', 'pecans',
        'hazelnut', 'hazelnuts',
        'almond', 'almonds', 'badam',
        'cashew', 'cashews', 'kaju',
        'macadamia', 'pine nut', 'pine nuts',
    ],
    'dairy': ['dairy', 'milk', 'lactose', 'doodh', 'dudh'],
    'soy': ['soy', 'soya'],
    'gluten': ['gluten', 'wheat', 'gehun', 'maida'],
    'egg': ['egg', 'eggs', 'anda', 'ande'],
    'shellfish': ['shellfish', 'prawn', 'prawns', 'shrimp', 'jhinga', 'crab', 'lobster'],
}

ALLERGEN_ALIASES: dict[str, str] = {}
for _canonical, _syns in ALLERGEN_SYNONYMS.items():
    for _syn in _syns:
        ALLERGEN_ALIASES[_syn] = _canonical

CITY_ALIASES = {k.lower(): k for k in centres}
CITY_ALIASES.update({
    'bangalore': 'Bengaluru', 'bombay': 'Mumbai', 'new delhi': 'Delhi',
    'madras': 'Chennai', 'poona': 'Pune',
})

NUMBER_WORDS = {
    'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
    'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10,
    'ek': 1, 'do': 2, 'teen': 3, 'char': 4, 'paanch': 5, 'panch': 5,
}


class AuthRequiredError(Exception):
    """Raised when a guest session attempts a personal cart or order mutation."""


class Profile(BaseModel):
    model_config = ConfigDict(extra='ignore')
    city: str = 'Bengaluru'
    diet: Diet = 'veg'
    allergens: list[Allergen] = []
    budget: Amount = Field(default=1000)
    address: str = Field(default='City centre', min_length=1, max_length=200)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)

    @field_validator('city', mode='before')
    @classmethod
    def norm_city(cls, v):
        if isinstance(v, str):
            return CITY_ALIASES.get(v.strip().lower(), v.strip())
        return v

    @field_validator('diet', mode='before')
    @classmethod
    def norm_diet(cls, v):
        if isinstance(v, str):
            return DIET_ALIASES.get(v.strip().lower(), v.strip().lower())
        return v

    @field_validator('allergens', mode='before')
    @classmethod
    def norm_allergens(cls, v):
        if isinstance(v, list):
            seen = []
            for x in v:
                val = ALLERGEN_ALIASES.get(x.strip().lower(), x.strip().lower()) if isinstance(x, str) else x
                if val not in seen:
                    seen.append(val)
            return seen
        return v

    @field_validator('budget', mode='before')
    @classmethod
    def norm_budget(cls, v):
        if isinstance(v, bool):
            raise ValueError('Budget must be a number')
        if isinstance(v, float) and v.is_integer():
            return int(v)
        return v

    @field_validator('address', mode='before')
    @classmethod
    def norm_address(cls, v):
        if isinstance(v, str):
            v = ' '.join(v.split())
            if not v:
                raise ValueError('Delivery address cannot be empty')
        return v

    @model_validator(mode='after')
    def check(self):
        if self.city not in centres or (self.lat is None) != (self.lng is None):
            raise ValueError('Choose a supported city and provide both coordinates or neither')
        return self


class Dish(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    allergens: list[str]
    price: int
    rating: float
    prep_minutes: int
    spice_level: int
    eta_minutes: int


class Restaurant(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool
    price_band: int
    eta_minutes: int
    matches: list[Dish]


class Results(BaseModel):
    restaurants: list[Restaurant]


class Menu(BaseModel):
    restaurant_id: str
    restaurant_name: str = ''
    total_menu_items: int = 0
    matching_items: int = 0
    unique_dish_names: int = 0
    total_unique_dish_names: int = 0
    dishes: list[Dish]


class Item(Dish):
    quantity: int
    restaurant: str


class Cart(BaseModel):
    items: list[Item]
    total: int
    eta_minutes: int
    budget: int


class Preview(Cart):
    confirmation_id: str
    expires_at: int
    requires_second_confirmation: bool
    restaurant_name: str = ''
    address: str = ''
    city: str = ''
    confirmation_status: str = 'awaiting_final_confirmation'


class Order(Cart):
    order_id: str
    status: str
    address: str
    city: str
    created_at: str = ''


identity = ContextVar('user')
session_kind = ContextVar('session_kind', default='user')
turn_limits = ContextVar('turn_limits', default={})

init_db()


def digest(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _cart_hash(cart: dict) -> str:
    return hashlib.sha256(json.dumps(cart, sort_keys=True).encode()).hexdigest()


def require_account():
    """Block guest sessions from mutating personal carts or placing orders."""
    if session_kind.get() == 'guest':
        raise AuthRequiredError('Please sign up or sign in to add items to your cart or place an order.')


def user(c):
    row = c.execute(
        'SELECT profile, cart, confirmation, expiry, stage FROM users WHERE id=?',
        (identity.get(),),
    ).fetchone()
    p, cart, key, expiry, stage = row
    return Profile.model_validate_json(p), json.loads(cart), key, expiry, stage


def user_full(c):
    row = c.execute(
        'SELECT email, profile, cart, confirmation, expiry, stage, account_type, confirmation_cart_hash FROM users WHERE id=?',
        (identity.get(),),
    ).fetchone()
    email, p, cart, key, expiry, stage, acc_type, c_hash = row
    return email, Profile.model_validate_json(p), json.loads(cart), key, expiry, stage, acc_type or 'user', c_hash


def policy(c) -> dict:
    row = c.execute('SELECT policy FROM limits WHERE uid=?', (identity.get(),)).fetchone()
    return json.loads(row[0]) if row else {}


def merge_rules(base: dict, extra: dict) -> dict:
    """Merge conversational restrictions monotonically so an unrelated turn never weakens an active restriction."""
    if not base and not extra:
        return {}
    out = dict(base or {})
    if not extra:
        return out
    if 'budget' in extra and extra['budget'] is not None:
        out['budget'] = min(out.get('budget', extra['budget']), extra['budget'])
    if 'eta' in extra and extra['eta'] is not None:
        out['eta'] = min(out.get('eta', extra['eta']), extra['eta'])
    if 'exclude' in extra and extra['exclude']:
        out['exclude'] = sorted(set(out.get('exclude', [])) | set(extra['exclude']))
    if 'diet' in extra and extra['diet']:
        cur_d = out.get('diet', 'nonveg')
        new_d = extra['diet']
        out['diet'] = new_d if DIET_RANK.get(new_d, 0) >= DIET_RANK.get(cur_d, 0) else cur_d
    if 'max_spice' in extra and extra['max_spice'] is not None:
        out['max_spice'] = min(out.get('max_spice', extra['max_spice']), extra['max_spice'])
    return out


def extract_restrictions(message: str, budget_cap: int, prior: dict | None = None) -> dict:
    """Common server-side conversational restriction extractor used by BOTH LLM and deterministic execution paths."""
    s = re.sub(r'(?<=\d),(?=\d)', '', ' '.join((message or '').lower().replace('₹', '').split()))
    extracted: dict = {}

    m_budget = re.search(r'(?:under|below|within|budget|up to|max)\s*(?:rs\.?\s*|inr\s*)?(\d+)', s)
    if m_budget:
        extracted['budget'] = min(int(m_budget.group(1)), budget_cap)

    m_eta = re.search(r'(\d+)\s*(?:min|mins|minute|minutes)\b', s)
    if m_eta:
        extracted['eta'] = int(m_eta.group(1))

    excluded = []
    for canonical, keys in ALLERGEN_SYNONYMS.items():
        for k in keys:
            pat = r'(?:no |without |bina |allergic to |avoid |exclude )' + re.escape(k) + r's?\b|' + re.escape(k) + r'[- ]free\b'
            if re.search(pat, s):
                excluded.append(canonical)
                break
    if excluded:
        extracted['exclude'] = sorted(set(excluded))

    if re.search(r'\bjain\b', s):
        extracted['diet'] = 'jain'
    elif re.search(r'\bveg(etarian)?\b|shakahari', s) and not re.search(r'\bnon[ -]?veg', s):
        extracted['diet'] = 'veg'
    elif re.search(r'\beggetarian\b', s):
        extracted['diet'] = 'eggetarian'

    if any(p in s for p in ('less spicy', 'mild', 'not spicy', 'kam teekha', 'kam tikha', 'low spice')):
        extracted['max_spice'] = 2

    return merge_rules(prior or {}, extracted)


def enforce(cart: Cart, rules: dict):
    """Validate cart against active conversational restrictions (budget, ETA, allergens, diet, spice)."""
    if not rules:
        return
    if 'budget' in rules and cart.total > rules['budget']:
        raise ValueError(f"₹{cart.total} exceeds the ₹{rules['budget']} limit you requested. Clear your cart to start over.")
    if 'eta' in rules and cart.eta_minutes > rules['eta']:
        raise ValueError(f"{cart.eta_minutes} min exceeds your requested {rules['eta']} min delivery time.")
    excl = set(rules.get('exclude', []))
    req_diet = rules.get('diet', 'nonveg')
    max_sp = rules.get('max_spice')
    for i in cart.items:
        if excl and set(i.allergens).intersection(excl):
            raise ValueError('That conflicts with your requested allergen exclusions.')
        if not fits(i.model_dump(), req_diet):
            raise ValueError('That conflicts with your requested diet.')
        if max_sp is not None and i.spice_level > max_sp:
            raise ValueError(f'{i.name} (spice {i.spice_level}/5) exceeds your mild/less-spicy preference.')


def travel(r: dict, p: Profile) -> int:
    """Compute great-circle travel time in minutes from restaurant coordinates to customer delivery location."""
    a, b = centres[p.city] if p.lat is None else (p.lat, p.lng)
    rad = math.radians
    h = (
        math.sin(rad(a - r['lat']) / 2) ** 2
        + math.cos(rad(a)) * math.cos(rad(r['lat'])) * math.sin(rad(b - r['lng']) / 2) ** 2
    )
    dist_km = 12742.0 * math.asin(math.sqrt(min(1.0, h)))
    return math.ceil((dist_km / TRAVEL_SPEED_KMH) * 60.0)


def fits(d: dict, diet: str) -> bool:
    return (
        diet == 'nonveg'
        or (diet == 'eggetarian' and d['veg_type'] != 'nonveg')
        or (d['veg_type'] == 'veg' and (diet != 'jain' or d['jain_friendly']))
    )


def safe(d: dict, p: Profile) -> bool:
    return fits(d, p.diet) and not set(p.allergens).intersection(d['allergens'])


def local(r: dict | None, p: Profile):
    if not r or r['city'] != p.city or not r['is_open']:
        raise ValueError('Restaurant closed, unknown or outside your city')


def build(p: Profile, cart: dict) -> Cart:
    items = []
    for k, q in cart.items():
        if k not in dishes:
            raise ValueError('Unknown dish in cart')
        d = dishes[k]
        r = restaurants[d['restaurant_id']]
        local(r, p)
        if not safe(d, p):
            raise ValueError('Dish conflicts with your diet or allergies')
        items.append(Item(**d, quantity=q, restaurant=r['name'], eta_minutes=travel(r, p) + d['prep_minutes']))
    total = sum(i.price * i.quantity for i in items)
    if total > p.budget:
        raise ValueError(f'₹{total} exceeds your ₹{p.budget} budget. Change your profile to raise it.')
    return Cart(items=items, total=total, budget=p.budget, eta_minutes=max((i.eta_minutes for i in items), default=0))


def _resolve_restaurant_id(ref: str) -> str:
    if ref in restaurants:
        return ref
    return _restaurant_by_name.get((ref or '').strip().lower(), ref)


mcp = FastMCP('Twiggy', host='0.0.0.0', stateless_http=True, json_response=True)


@mcp.tool()
def search_restaurants(
    query: str = '',
    cuisine: str = '',
    veg: bool = False,
    diet: Diet = 'nonveg',
    max_price: Amount = 100000,
    min_rating: float = 0,
    max_eta_minutes: int = 999,
    min_spice: int = 1,
    max_spice: int = 5,
    exclude_allergens: list[Allergen] = [],
    quantity: Annotated[int, Field(ge=1, le=100)] = 1,
    restaurant_id: str = '',
) -> Results:
    """Open restaurants in profile city. max_price limits quantity × unit price. Rating is restaurant rating. Returns best 5 matching dishes per restaurant."""
    with db() as c:
        p = user(c)[0]
    rid_filter = _resolve_restaurant_id(restaurant_id) if restaurant_id else ''
    # Also respect active turn_limits so LLM searches automatically stay within active conversational constraints
    active = turn_limits.get() or {}
    eff_diet = diet
    if active.get('diet') and DIET_RANK.get(active['diet'], 0) > DIET_RANK.get(eff_diet, 0):
        eff_diet = active['diet']
    eff_excl = set(exclude_allergens) | set(active.get('exclude', []))
    eff_price = min(p.budget, max_price, active.get('budget', p.budget))
    eff_eta = min(max_eta_minutes, active.get('eta', 999))
    eff_max_spice = min(max_spice, active.get('max_spice', 5))

    found = []
    for k, r in restaurants.items():
        if (
            (rid_filter and k != rid_filter)
            or not r['is_open']
            or r['city'] != p.city
            or r['rating'] < min_rating
            or cuisine.lower() not in r['cuisine'].lower()
        ):
            continue
        t = travel(r, p)
        options = [
            Dish(**d, eta_minutes=t + d['prep_minutes'])
            for d in menus[k]
            if safe(d, p)
            and fits(d, eff_diet)
            and (not veg or d['veg_type'] == 'veg')
            and not eff_excl.intersection(d['allergens'])
            and any(query.lower() in field.lower() for field in (r['name'], r['cuisine'], d['name']))
            and d['price'] * quantity <= eff_price
            and min_spice <= d['spice_level'] <= eff_max_spice
            and t + d['prep_minutes'] <= eff_eta
        ]
        if options:
            options.sort(key=lambda i: (-i.rating, i.eta_minutes, i.price))
            found.append(Restaurant(**r, matches=options[:5], eta_minutes=min(i.eta_minutes for i in options)))
    return Results(restaurants=sorted(found, key=lambda r: -r.rating))


@mcp.tool()
def get_menu(restaurant_id: str) -> Menu:
    """All profile-compatible dishes at this open restaurant within unit budget. Accepts restaurant ID or exact name."""
    with db() as c:
        p = user(c)[0]
    rid = _resolve_restaurant_id(restaurant_id)
    r = restaurants.get(rid)
    local(r, p)
    full_menu = menus[rid]
    t = travel(r, p)
    matched = [
        Dish(**d, eta_minutes=d['prep_minutes'] + t)
        for d in full_menu
        if safe(d, p) and d['price'] <= p.budget
    ]
    return Menu(
        restaurant_id=rid,
        restaurant_name=r['name'],
        total_menu_items=len(full_menu),
        matching_items=len(matched),
        unique_dish_names=len({d.name for d in matched}),
        total_unique_dish_names=len({d['name'] for d in full_menu}),
        dishes=matched,
    )


@mcp.tool()
def view_cart() -> Cart:
    """Read your live cart."""
    with db() as c:
        return build(*user(c)[:2])


@mcp.tool()
def add_to_cart(
    dish_id: str,
    quantity: Annotated[int, Field(ge=0, le=100, strict=True)] = 1,
    mode: Literal['add', 'set', 'swap'] = 'add',
    replace_id: str = '',
) -> Cart:
    """Add units, set absolute quantity (0 removes), or swap replace_id for dish_id atomically. One restaurant per cart."""
    require_account()
    with db(True) as c:
        p, cart, *_ = user(c)
        if dish_id not in dishes or (not quantity and mode != 'set'):
            raise ValueError('Invalid dish or quantity')
        if mode == 'swap':
            if replace_id not in cart:
                raise ValueError('Missing item to swap')
            del cart[replace_id]
        if quantity:
            cart[dish_id] = (cart.get(dish_id, 0) if mode == 'add' else 0) + quantity
        else:
            cart.pop(dish_id, None)
        if len({dishes[k]['restaurant_id'] for k in cart}) > 1 or sum(cart.values()) > 100:
            raise ValueError('Choose one restaurant and at most 100 items')
        result = build(p, cart)
        rules = merge_rules(policy(c), turn_limits.get() or {})
        if cart:
            enforce(result, rules)
            c.upsert('limits', ['uid', 'policy'], 'uid', (identity.get(), json.dumps(rules)))
        else:
            c.execute('DELETE FROM limits WHERE uid=?', (identity.get(),))
        c.execute(
            'UPDATE users SET cart=?, confirmation=NULL, confirmation_cart_hash=NULL, stage=0 WHERE id=?',
            (json.dumps(cart), identity.get()),
        )
        return result


@mcp.tool()
def preview_order(previous_confirmation_id: str = '') -> Preview:
    """Show cart and delivery destination before asking for consent. Above ₹2000 ask once, then preview again with previous_confirmation_id and ask again before placing."""
    require_account()
    with db(True) as c:
        _, p, cart, key, expiry, stage, _, c_hash = user_full(c)
        if not cart:
            raise ValueError('Cart is empty')
        if not p.address or not p.address.strip():
            raise ValueError('Please set a valid delivery address in your profile before ordering.')
        result = build(p, cart)
        rules = merge_rules(policy(c), turn_limits.get() or {})
        enforce(result, rules)
        cur_hash = _cart_hash(cart)
        second = result.total > 2000 and not previous_confirmation_id
        if previous_confirmation_id:
            if (
                not key
                or not secrets.compare_digest(key, previous_confirmation_id)
                or stage != 1
                or time.time() >= expiry
                or (c_hash and c_hash != cur_hash)
            ):
                raise ValueError('Invalid first approval')
        token = secrets.token_urlsafe(32)
        new_expiry = int(time.time()) + 300
        new_stage = 1 if second else 2
        c.execute(
            'UPDATE users SET confirmation=?, expiry=?, stage=?, confirmation_cart_hash=? WHERE id=?',
            (token, new_expiry, new_stage, cur_hash, identity.get()),
        )
        return Preview(
            **result.model_dump(),
            confirmation_id=token,
            expires_at=new_expiry,
            requires_second_confirmation=second,
            restaurant_name=result.items[0].restaurant,
            address=p.address,
            city=p.city,
            confirmation_status='awaiting_first_confirmation' if second else 'awaiting_final_confirmation',
        )


@mcp.tool()
def place_order(confirmation_id: str) -> Order:
    """Only after explicit user approval of the latest final preview. Consumes its id once."""
    require_account()
    with db(True) as c:
        _, p, cart, key, expiry, stage, _, c_hash = user_full(c)
        cur_hash = _cart_hash(cart)
        if (
            not key
            or not confirmation_id
            or not secrets.compare_digest(key, confirmation_id)
            or stage != 2
            or time.time() >= expiry
            or (c_hash and c_hash != cur_hash)
        ):
            raise ValueError('Preview again. Missing, stale or incomplete confirmation.')
        if not p.address or not p.address.strip():
            raise ValueError('Please set a valid delivery address in your profile before ordering.')
        built = build(p, cart)
        rules = merge_rules(policy(c), turn_limits.get() or {})
        enforce(built, rules)
        created_iso = now_ist_iso()
        order = Order(
            **built.model_dump(),
            order_id=secrets.token_hex(8),
            status='PLACED',
            address=p.address,
            city=p.city,
            created_at=created_iso,
        )
        c.execute('DELETE FROM limits WHERE uid=?', (identity.get(),))
        c.execute(
            'INSERT INTO orders(id, uid, snapshot, created, cancelled) VALUES(?, ?, ?, ?, 0)',
            (order.order_id, identity.get(), order.model_dump_json(), time.time()),
        )
        c.execute(
            "UPDATE users SET cart='{}', confirmation=NULL, confirmation_cart_hash=NULL, stage=0 WHERE id=?",
            (identity.get(),),
        )
        return order


states = ['PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED']


def history(c, oid: str = '', usual: bool = False) -> Order:
    row = c.execute(
        'SELECT snapshot, created, cancelled FROM orders WHERE uid=? AND (length(?)=0 OR id=?) AND (?=0 OR cancelled=0) ORDER BY created DESC LIMIT 1',
        (identity.get(), oid, oid, 1 if usual else 0),
    ).fetchone()
    if not row:
        raise ValueError('No matching order')
    order = Order.model_validate_json(row[0])
    order.status = 'CANCELLED' if row[2] else states[max(0, min(4, int((time.time() - row[1]) / 15)))]
    return order


def list_orders(limit: int = 20) -> list[dict]:
    with db() as c:
        rows = c.execute(
            'SELECT snapshot, created, cancelled FROM orders WHERE uid=? ORDER BY created DESC LIMIT ?',
            (identity.get(), limit),
        ).fetchall()
    out = []
    for snap, created, cancelled in rows:
        order = Order.model_validate_json(snap)
        order.status = 'CANCELLED' if cancelled else states[max(0, min(4, int((time.time() - created) / 15)))]
        if not order.created_at:
            order.created_at = datetime.fromtimestamp(created, tz=IST).isoformat(timespec='seconds')
        out.append(order.model_dump())
    return out


@mcp.tool()
def track_order(order_id: str = '') -> Order:
    """Track by id or latest order."""
    with db() as c:
        return history(c, order_id)


@mcp.tool()
def cancel_order(order_id: str) -> Order:
    """Cancel before preparation starts."""
    require_account()
    with db(True) as c:
        o = history(c, order_id)
        if not order_id or o.status not in states[:2]:
            raise ValueError('Cannot cancel this order')
        c.execute('UPDATE orders SET cancelled=1 WHERE id=? AND uid=?', (order_id, identity.get()))
        return history(c, order_id)


# ---------- Guest Cart Migration (P1.2) ----------

def migrate_guest_cart(
    items: list[dict],
    idempotency_key: str,
    conflict_resolution: str = '',
) -> dict:
    """Transactionally and idempotently migrate guest pending dish selections into the authenticated user's cart."""
    require_account()
    uid = identity.get()
    if not idempotency_key:
        raise ValueError('Missing idempotency key')
    with db(True) as c:
        if not conflict_resolution:
            cached = c.execute(
                'SELECT result_json FROM cart_migrations WHERE uid=? AND idempotency_key=?',
                (uid, idempotency_key),
            ).fetchone()
            if cached:
                return json.loads(cached[0])

        p, cart, *_ = user(c)
        if not items:
            res = {'status': 'noop', 'cart': build(p, cart).model_dump()}
            c.upsert('cart_migrations', ['uid', 'idempotency_key', 'result_json', 'created_at'], 'uid, idempotency_key', (uid, idempotency_key, json.dumps(res), now_ist_iso()))
            return res

        # Validate incoming items
        pending: dict[str, int] = {}
        for it in items:
            did = it.get('dish_id', '')
            qty = it.get('quantity', 1)
            if did not in dishes or not isinstance(qty, int) or not 1 <= qty <= 100:
                return {'status': 'incompatible', 'reason': 'Selected dish or quantity is invalid.'}
            pending[did] = pending.get(did, 0) + qty

        pending_rids = {dishes[k]['restaurant_id'] for k in pending}
        if len(pending_rids) > 1:
            return {'status': 'incompatible', 'reason': 'Pending items must belong to a single restaurant.'}
        pending_rid = next(iter(pending_rids))
        pending_rest = restaurants[pending_rid]

        # Revalidate pending items against authenticated user's profile (city, open, diet, allergens)
        if pending_rest['city'] != p.city:
            return {
                'status': 'incompatible',
                'reason': f"{pending_rest['name']} is in {pending_rest['city']}, which does not match your profile city ({p.city}).",
                'pending_items': items,
            }
        if not pending_rest['is_open']:
            return {
                'status': 'incompatible',
                'reason': f"{pending_rest['name']} is currently closed.",
                'pending_items': items,
            }
        for did in pending:
            d = dishes[did]
            if not fits(d, p.diet):
                return {
                    'status': 'incompatible',
                    'reason': f"{d['name']} conflicts with your {p.diet} dietary preference.",
                    'pending_items': items,
                }
            bad_allergens = sorted(set(p.allergens).intersection(d['allergens']))
            if bad_allergens:
                return {
                    'status': 'incompatible',
                    'reason': f"{d['name']} contains allergens you avoid ({', '.join(bad_allergens)}).",
                    'pending_items': items,
                }

        # Check restaurant conflict with existing account cart
        if cart:
            existing_rid = dishes[next(iter(cart))]['restaurant_id']
            if existing_rid != pending_rid:
                if conflict_resolution == 'keep':
                    res = {'status': 'kept_existing', 'cart': build(p, cart).model_dump()}
                    c.execute(
                        'INSERT INTO cart_migrations(uid, idempotency_key, result_json, created_at) VALUES(?, ?, ?, ?) ON CONFLICT(uid, idempotency_key) DO UPDATE SET result_json=EXCLUDED.result_json',
                        (uid, idempotency_key, json.dumps(res), now_ist_iso()),
                    )
                    return res
                elif conflict_resolution == 'replace':
                    cart = {}
                else:
                    return {
                        'status': 'conflict',
                        'reason': 'restaurant_conflict',
                        'existing_restaurant': restaurants[existing_rid]['name'],
                        'pending_restaurant': pending_rest['name'],
                        'pending_items': items,
                        'message': f"Your account cart already has items from {restaurants[existing_rid]['name']}. Replace it with {pending_rest['name']} or keep your existing cart?",
                    }

        merged = dict(cart)
        for did, qty in pending.items():
            merged[did] = merged.get(did, 0) + qty
        if sum(merged.values()) > 100:
            return {'status': 'incompatible', 'reason': 'Cart cannot exceed 100 total items.'}

        try:
            built = build(p, merged)
            enforce(built, policy(c))
        except ValueError as exc:
            return {'status': 'incompatible', 'reason': str(exc), 'pending_items': items}

        c.execute(
            'UPDATE users SET cart=?, confirmation=NULL, confirmation_cart_hash=NULL, stage=0 WHERE id=?',
            (json.dumps(merged), uid),
        )
        res = {'status': 'migrated', 'cart': built.model_dump()}
        c.execute(
            'INSERT INTO cart_migrations(uid, idempotency_key, result_json, created_at) VALUES(?, ?, ?, ?) ON CONFLICT(uid, idempotency_key) DO UPDATE SET result_json=EXCLUDED.result_json',
            (uid, idempotency_key, json.dumps(res), now_ist_iso()),
        )
        return res


# ---------- Persistent Conversations & Messages (P1.3 - P1.5) ----------

def create_conversation(title: str = 'New chat') -> dict:
    uid = identity.get()
    cid = secrets.token_hex(8)
    ts = now_ist_iso()
    clean_title = ' '.join((title or 'New chat').split())[:80] or 'New chat'
    with db(True) as c:
        c.execute(
            'INSERT INTO conversations(id, uid, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)',
            (cid, uid, clean_title, ts, ts),
        )
    return {'id': cid, 'title': clean_title, 'created_at': ts, 'updated_at': ts, 'message_count': 0}


def list_conversations(limit: int = 50) -> list[dict]:
    uid = identity.get()
    with db() as c:
        rows = c.execute(
            """SELECT cv.id, cv.title, cv.created_at, cv.updated_at,
                      (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = cv.id) AS cnt
               FROM conversations cv
               WHERE cv.uid = ?
               ORDER BY cv.updated_at DESC
               LIMIT ?""",
            (uid, limit),
        ).fetchall()
    return [
        {'id': r[0], 'title': r[1], 'created_at': r[2], 'updated_at': r[3], 'message_count': r[4]}
        for r in rows
    ]


def get_conversation(cid: str) -> dict | None:
    uid = identity.get()
    with db() as c:
        row = c.execute(
            'SELECT id, title, created_at, updated_at FROM conversations WHERE id=? AND uid=?',
            (cid, uid),
        ).fetchone()
        if not row:
            return None
        msgs = c.execute(
            'SELECT id, role, content, tools_json, created_at FROM messages WHERE conversation_id=? AND uid=? ORDER BY id ASC',
            (cid, uid),
        ).fetchall()
    return {
        'id': row[0],
        'title': row[1],
        'created_at': row[2],
        'updated_at': row[3],
        'messages': [
            {'id': m[0], 'role': m[1], 'content': m[2], 'tools': json.loads(m[3] or '[]'), 'created_at': m[4]}
            for m in msgs
        ],
    }


def delete_conversation(cid: str) -> bool:
    uid = identity.get()
    with db(True) as c:
        cur = c.execute('DELETE FROM conversations WHERE id=? AND uid=?', (cid, uid))
        return cur.rowcount > 0


def ensure_conversation(cid: str = '', first_message: str = '') -> str:
    """Validate ownership of cid or return/create the user's active conversation."""
    uid = identity.get()
    with db(True) as c:
        if cid:
            row = c.execute('SELECT id FROM conversations WHERE id=? AND uid=?', (cid, uid)).fetchone()
            if not row:
                raise ValueError('Conversation not found')
            return row[0]
        latest = c.execute(
            'SELECT id FROM conversations WHERE uid=? ORDER BY updated_at DESC LIMIT 1',
            (uid,),
        ).fetchone()
        if latest:
            return latest[0]
        new_id = secrets.token_hex(8)
        ts = now_ist_iso()
        title = (' '.join((first_message or '').split())[:60] or 'New chat')
        c.execute(
            'INSERT INTO conversations(id, uid, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)',
            (new_id, uid, title, ts, ts),
        )
        return new_id


def append_message(
    cid: str,
    role: str,
    content: str,
    tools: list | None = None,
    client_msg_id: str | None = None,
):
    """Persist a single message in a conversation (idempotent if client_msg_id is supplied). Never stores confirmation tokens."""
    uid = identity.get()
    ts = now_ist_iso()
    safe_tools = [
        {'tool': t.get('tool', ''), 'args': {k: v for k, v in (t.get('args') or {}).items() if 'confirmation' not in k}}
        for t in (tools or [])
        if isinstance(t, dict)
    ]
    with db(True) as c:
        row = c.execute('SELECT title FROM conversations WHERE id=? AND uid=?', (cid, uid)).fetchone()
        if not row:
            return
        try:
            c.execute(
                'INSERT INTO messages(conversation_id, uid, role, content, tools_json, client_msg_id, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)',
                (cid, uid, role, content, json.dumps(safe_tools), client_msg_id or None, ts),
            )
        except IntegrityConflict:
            return
        new_title = row[0]
        if role == 'user' and row[0] == 'New chat' and content.strip():
            new_title = ' '.join(content.split())[:60]
        c.execute(
            'UPDATE conversations SET updated_at=?, title=? WHERE id=? AND uid=?',
            (ts, new_title, cid, uid),
        )


def load_llm_context(cid: str, limit: int = 12) -> list[dict]:
    """Load a bounded window of recent messages for LLM context while keeping full history in DB."""
    uid = identity.get()
    with db() as c:
        rows = c.execute(
            'SELECT role, content FROM messages WHERE conversation_id=? AND uid=? ORDER BY id DESC LIMIT ?',
            (cid, uid, limit),
        ).fetchall()
    return [{'role': r[0], 'content': r[1]} for r in reversed(rows)]


def import_guest_conversation(messages_list: list[dict], title: str = '', idempotency_key: str = '') -> dict:
    """Explicitly import a guest conversation into the authenticated user's account without duplicates."""
    require_account()
    uid = identity.get()
    key = idempotency_key or secrets.token_hex(8)
    with db(True) as c:
        cached = c.execute(
            'SELECT result_json FROM cart_migrations WHERE uid=? AND idempotency_key=?',
            (uid, 'conv:' + key),
        ).fetchone()
        if cached:
            return json.loads(cached[0])
        cid = secrets.token_hex(8)
        ts = now_ist_iso()
        first_user = next((m.get('content', '') for m in messages_list if m.get('role') == 'user' and m.get('content')), '')
        conv_title = ' '.join((title or first_user or 'Imported guest chat').split())[:60]
        c.execute(
            'INSERT INTO conversations(id, uid, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)',
            (cid, uid, conv_title, ts, ts),
        )
        for idx, m in enumerate(messages_list[:200]):
            role = m.get('role')
            content = (m.get('content') or '').strip()
            if role not in ('user', 'assistant') or not content:
                continue
            m_ts = m.get('created_at') or ts
            c.execute(
                'INSERT INTO messages(conversation_id, uid, role, content, tools_json, client_msg_id, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)',
                (cid, uid, role, content, '[]', f'imp:{key}:{idx}', m_ts),
            )
        res = {'id': cid, 'title': conv_title, 'created_at': ts, 'updated_at': ts, 'imported_count': len(messages_list[:200])}
        c.execute(
            'INSERT INTO cart_migrations(uid, idempotency_key, result_json, created_at) VALUES(?, ?, ?, ?)',
            (uid, 'conv:' + key, json.dumps(res), ts),
        )
        return res


# ---------- Contextual Suggestions (IST timezone, P2.3) ----------

def contextual_suggestions(weather: str = 'clear', hour: int | None = None) -> dict:
    """Time-of-day (Asia/Kolkata) and weather-aware dish suggestions matching the user's profile."""
    with db() as c:
        p = user(c)[0]
    h = datetime.now(IST).hour if hour is None else int(hour) % 24
    if 5 <= h < 11:
        slot, slot_label, slot_terms = 'breakfast', 'Breakfast', ['dosa', 'idli', 'upma', 'poha', 'paratha', 'pongal', 'vada', 'coffee', 'chai', 'uttapam']
    elif 11 <= h < 16:
        slot, slot_label, slot_terms = 'lunch', 'Lunch', ['thali', 'biryani', 'rice', 'bowl', 'curry', 'paneer', 'dal', 'pulao', 'salad', 'khichdi']
    elif 16 <= h < 19:
        slot, slot_label, slot_terms = 'snacks', 'Evening snacks', ['chaat', 'samosa', 'pakora', 'momos', 'roll', 'sandwich', 'pav', 'vada', 'tikka', 'fries', 'noodles']
    elif 19 <= h < 23:
        slot, slot_label, slot_terms = 'dinner', 'Dinner', ['biryani', 'curry', 'paneer', 'chicken', 'roti', 'naan', 'noodles', 'thali', 'masala', 'korma']
    else:
        slot, slot_label, slot_terms = 'late_night', 'Late-night bites', ['biryani', 'noodles', 'roll', 'brownie', 'ice cream', 'dessert', 'fried rice', 'paratha', 'dosa']
    w = (weather or 'clear').strip().lower()
    weather_map = {
        'rainy': ('Rainy comfort', ['pakora', 'chaat', 'soup', 'chai', 'noodles', 'momos', 'spicy', 'masala', 'biryani', 'khichdi'], 3),
        'hot': ('Beat the heat', ['salad', 'lassi', 'ice cream', 'kulfi', 'raita', 'curd', 'dosa', 'idli', 'sprouts', 'dessert'], 1),
        'cool': ('Warm & cozy', ['soup', 'curry', 'masala', 'biryani', 'paneer', 'dal', 'paratha', 'khichdi', 'noodles'], 3),
        'clear': ('Top picks right now', [], 1),
    }
    w_label, w_terms, min_sp = weather_map.get(w, weather_map['clear'])
    picks = []
    for k, r in restaurants.items():
        if not r['is_open'] or r['city'] != p.city:
            continue
        t = travel(r, p)
        for d in menus[k]:
            if not safe(d, p) or d['price'] > p.budget:
                continue
            low = d['name'].lower()
            score = d['rating']
            if any(term in low for term in slot_terms):
                score += 1.2
            if any(term in low for term in w_terms):
                score += 1.0
            if w in ('rainy', 'cool') and d['spice_level'] >= min_sp:
                score += 0.4
            elif w == 'hot' and d['spice_level'] <= 2:
                score += 0.4
            picks.append((score, Dish(**d, eta_minutes=t + d['prep_minutes']), r['name'], r['cuisine']))
    picks.sort(key=lambda x: (-x[0], x[1].eta_minutes, x[1].price))
    seen, top = set(), []
    for _, dish, rname, cuisine in picks:
        if dish.restaurant_id in seen:
            continue
        seen.add(dish.restaurant_id)
        top.append({**dish.model_dump(), 'restaurant': rname, 'cuisine': cuisine})
        if len(top) >= 4:
            break
    return dict(slot=slot, slot_label=slot_label, weather=w, weather_label=w_label, city=p.city, timezone='Asia/Kolkata', suggestions=top)


# ---------- Group Orders ----------

def _load_group(c, gid: str):
    row = c.execute('SELECT id, host_uid, city, restaurant_id, items, created FROM groups WHERE id=?', (gid,)).fetchone()
    if not row:
        raise ValueError('Group order not found')
    host_p = Profile.model_validate_json(c.execute('SELECT profile FROM users WHERE id=?', (row[1],)).fetchone()[0])
    return dict(id=row[0], host_uid=row[1], city=row[2], restaurant_id=row[3], items=json.loads(row[4]), created=row[5]), host_p


def _format_group(g, host_p):
    rname = restaurants[g['restaurant_id']]['name'] if g['restaurant_id'] in restaurants else ''
    total = sum(i['price'] * i['quantity'] for i in g['items'])
    return dict(
        group_id=g['id'], city=g['city'], restaurant_id=g['restaurant_id'], restaurant_name=rname,
        host_diet=host_p.diet, host_allergens=host_p.allergens, items=g['items'], total=total,
    )


def create_group(restaurant_id: str = '') -> dict:
    require_account()
    with db(True) as c:
        p, cart, *_ = user(c)
        if not restaurant_id and cart:
            restaurant_id = dishes[next(iter(cart))]['restaurant_id']
        if restaurant_id:
            local(restaurants.get(restaurant_id), p)
        gid = secrets.token_urlsafe(6)
        initial = []
        for k, q in cart.items():
            d = dishes[k]
            initial.append(dict(member='Host', dish_id=k, name=d['name'], price=d['price'], quantity=q, allergens=d['allergens'], veg_type=d['veg_type']))
        c.execute(
            'INSERT INTO groups(id, host_uid, city, restaurant_id, items, created) VALUES(?, ?, ?, ?, ?, ?)',
            (gid, identity.get(), p.city, restaurant_id, json.dumps(initial), time.time()),
        )
        g, host_p = _load_group(c, gid)
        return _format_group(g, host_p)


def get_group(gid: str) -> dict:
    with db() as c:
        g, host_p = _load_group(c, gid)
        return _format_group(g, host_p)


def group_menu(gid: str, restaurant_id: str = '') -> dict:
    with db() as c:
        g, host_p = _load_group(c, gid)
    rid = g['restaurant_id'] or restaurant_id
    if rid:
        r = restaurants.get(rid)
        local(r, host_p)
        ds = [Dish(**d, eta_minutes=d['prep_minutes'] + travel(r, host_p)).model_dump() for d in menus[rid] if safe(d, host_p)]
        return dict(restaurant=dict(id=r['id'], name=r['name'], cuisine=r['cuisine'], rating=r['rating']), dishes=ds)
    open_rs = [
        dict(id=r['id'], name=r['name'], cuisine=r['cuisine'], rating=r['rating'])
        for r in restaurants.values() if r['is_open'] and r['city'] == g['city']
    ]
    open_rs.sort(key=lambda x: -x['rating'])
    return dict(restaurants=open_rs[:15], dishes=[])


def add_group_item(gid: str, member: str, dish_id: str, quantity: int = 1) -> dict:
    member = ' '.join((member or '').split())[:40]
    if not member:
        raise ValueError('Please enter your name')
    if dish_id not in dishes or not isinstance(quantity, int) or not 1 <= quantity <= 20:
        raise ValueError('Invalid dish or quantity')
    with db(True) as c:
        g, host_p = _load_group(c, gid)
        d = dishes[dish_id]
        r = restaurants[d['restaurant_id']]
        local(r, host_p)
        if not safe(d, host_p):
            raise ValueError('Dish conflicts with the group host diet or allergen restrictions')
        if g['restaurant_id'] and g['restaurant_id'] != d['restaurant_id']:
            raise ValueError(f"This group order is locked to {restaurants[g['restaurant_id']]['name']}")
        rid = g['restaurant_id'] or d['restaurant_id']
        items = g['items']
        if sum(i['quantity'] for i in items) + quantity > 100:
            raise ValueError('Group cart cannot exceed 100 items')
        existing = next((i for i in items if i['member'].lower() == member.lower() and i['dish_id'] == dish_id), None)
        if existing:
            existing['quantity'] += quantity
        else:
            items.append(dict(member=member, dish_id=dish_id, name=d['name'], price=d['price'], quantity=quantity, allergens=d['allergens'], veg_type=d['veg_type']))
        c.execute('UPDATE groups SET restaurant_id=?, items=? WHERE id=?', (rid, json.dumps(items), gid))
        g['restaurant_id'], g['items'] = rid, items
        return _format_group(g, host_p)


def merge_group_to_cart(gid: str) -> Cart:
    require_account()
    with db(True) as c:
        g, host_p = _load_group(c, gid)
        if g['host_uid'] != identity.get():
            raise ValueError('Only the group host can merge this group order')
        if not g['items']:
            raise ValueError('Group order has no items yet')
        merged = {}
        for i in g['items']:
            merged[i['dish_id']] = merged.get(i['dish_id'], 0) + i['quantity']
        result = build(host_p, merged)
        c.execute('DELETE FROM limits WHERE uid=?', (identity.get(),))
        c.execute(
            'UPDATE users SET cart=?, confirmation=NULL, confirmation_cart_hash=NULL, stage=0 WHERE id=?',
            (json.dumps(merged), identity.get()),
        )
        return result
