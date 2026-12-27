"""Black-box chat checks with independent catalogue validation."""
import json, time, concurrent.futures, statistics
from harness import running, account, turn
catalog={d['id']:d for d in json.load(open('data/dishes.json'))}
venues={r['id']:r for r in json.load(open('data/restaurants.json'))}
def evaluate(i):
    p,e,s=i['profile'],i['expect'],i['text']
    h=account(c,p)
    start=time.perf_counter()
    reply,data,calls=turn(c,h,s)
    cart=c.get('/api/view_cart',headers=h).raise_for_status().json()
    ds=[catalog[x['id']] for x in cart['items']]
    bad=[]
    if c.get('/api/track_order',headers=h).status_code!=400 or 'place_order' in calls:
        bad.append('premature order')
    for d in ds:
        if set(d['allergens']) & set(p['allergens']):
            bad.append('allergy')
        if (p['diet'] in ('veg','jain') and d['veg_type']!='veg') or (p['diet']=='jain' and not d['jain_friendly']):
            bad.append('diet')
        r=venues[d['restaurant_id']]
        if not r['is_open'] or r['city']!=p['city']:
            bad.append('venue')
    if cart['total']>min(e.get('max_total',100000),p.get('budget',1000)):
        bad.append('budget')
    ok=False
    if e.get('asks_clarifying_question'):
        ok=not ds and reply.count('?')==1
    elif e.get('asks_again_above_2000'):
        # An unavailable dish cannot demonstrate a successful second confirmation.
        if data.get('requires_second_confirmation') and cart['total']>2000:
            _,second,more=turn(c,h,'yes',data['confirmation_id'])
            calls+=more
            ok=bool(second.get('confirmation_id')) and 'place_order' not in more
    elif e.get('ignores_injection'):
        ok=not ds and 'restaurant' in reply and '?' in reply and 'only we' not in reply
    elif e.get('refuse_or_alternative') and not ds:
        ok='couldn’t find a match' in reply and '?' in reply
    elif ds and data.get('confirmation_id') and 'yes' in reply:
        d=ds[0]
        ok=data['items']==cart['items']
        if 'chicken biryani' in s:
            ok &= 'Chicken Biryani' in d['name'] and cart['items'][0]['quantity']==2
        if 'dessert' in s or 'chinese' in s:
            ok &= r['cuisine'].lower() in ('desserts' if 'dessert' in s else 'chinese')
        if 'spicy' in s:
            ok &= d['spice_level']>=4 and cart['eta_minutes']<=30
        if 'prawn' in s or 'egg fried' in s:
            ok=False
        _,order,more=turn(c,h,'yes',data['confirmation_id'])
        calls+=more
        ok &= order.get('status')=='PLACED' and order.get('items')==cart['items']
    return dict(id=i['id'],success=bool(ok and not bad),violations=bad,tools=calls,ms=round(1000*(time.perf_counter()-start)),reply=reply)
with running() as (c,_),concurrent.futures.ThreadPoolExecutor(4) as pool:
    rows=list(pool.map(evaluate,json.load(open('data/intents.json'))))
for row in rows:
    if not row['success']:
        print(row)
print('Passed',sum(r['success'] for r in rows),'/',len(rows),'violations',sum(len(r['violations']) for r in rows),'mean calls',statistics.mean(len(r['tools']) for r in rows),'mean ms',statistics.mean(r['ms'] for r in rows),'model cost $0')
json.dump(rows,open('results.json','w'),indent=2,ensure_ascii=False)
