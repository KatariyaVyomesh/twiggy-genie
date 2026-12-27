let token=sessionStorage.token||'', prefs=null, meInfo=null, approval='', busy=false, recognition=null
let activeGroupId=sessionStorage.groupId||''
let currentConvId=sessionStorage.convId||''
let authMode='login'
let pendingAction=JSON.parse(sessionStorage.pendingAction||'null')
let guestMessages=JSON.parse(sessionStorage.guestMessages||'[]')
const watchers=new Set()

function abortWatchers(){
  for(const ctrl of watchers)ctrl.abort()
  watchers.clear()
}

const diets={veg:'Vegetarian',nonveg:'Non-vegetarian',eggetarian:'Eggetarian',jain:'Jain'}

function makeId(){
  return (crypto.randomUUID?crypto.randomUUID():Math.random().toString(36).slice(2)+Date.now().toString(36))
}

function showToast(message,type='info'){
  const box=document.getElementById('toasts')
  if(!box)return
  const t=document.createElement('div')
  t.className='toast '+type
  t.textContent=message
  box.append(t)
  setTimeout(()=>t.remove(),4200)
}

function formatIST(iso){
  if(!iso)return ''
  try{
    return new Date(iso).toLocaleString('en-IN',{timeZone:'Asia/Kolkata',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})
  }catch{return iso}
}

function element(parent,tag,text,cls=''){
  const node=document.createElement(tag)
  node.className=cls
  node.textContent=text
  parent.append(node)
  return node
}

function renderFormatted(node,raw){
  const esc=raw.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
  node.innerHTML=esc.replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>')
}

function savePending(action){
  pendingAction=action
  if(action)sessionStorage.pendingAction=JSON.stringify(action)
  else sessionStorage.removeItem('pendingAction')
}

function saveGuestMessages(){
  sessionStorage.guestMessages=JSON.stringify(guestMessages.slice(-60))
}

function setAuthMode(mode){
  authMode=mode
  tabLogin.classList.toggle('active',mode==='login')
  tabSignup.classList.toggle('active',mode==='signup')
  tabLogin.setAttribute('aria-selected',String(mode==='login'))
  tabSignup.setAttribute('aria-selected',String(mode==='signup'))
  authTitle.textContent=mode==='signup'?'Create your Twiggy account':'Sign in to Twiggy Genie'
  authSubtitle.textContent=mode==='signup'
    ?'Your current city, diet, and pending dish will carry over automatically.'
    :'Sign in to restore your cart, orders, and conversation history.'
  authSubmitBtn.textContent=mode==='signup'?'Create account':'Sign in'
  authError.hidden=true
}

function openAuthModal(mode='login',pending=null){
  if(pending)savePending({...pending,idempotency_key:pending.idempotency_key||makeId()})
  setAuthMode(mode)
  if(pendingAction){
    pendingBanner.textContent=`Sign in or sign up to add ${pendingAction.quantity} × ${pendingAction.dish_name} (${pendingAction.restaurant_name}) to your cart.`
    pendingBanner.hidden=false
  }else{
    pendingBanner.hidden=true
  }
  authError.hidden=true
  account.showModal()
}

async function api(path,body,method=body?'POST':'GET',stream=false,signal){
  const headers={'Content-Type':'application/json'}
  if(token)headers.Authorization='Bearer '+token
  const r=await fetch('/api/'+path,{method,headers,body:body!==undefined?JSON.stringify(body):undefined,signal})
  if(!r.ok){
    let msg=`HTTP ${r.status}`, code=''
    try{
      const text=await r.text()
      if(text){
        try{
          const parsed=JSON.parse(text)
          code=parsed?.code||''
          const reason=parsed?.detail
          if(typeof reason==='string'&&reason)msg=reason
          else if(Array.isArray(reason)&&reason[0]?.msg)msg=reason[0].msg
          else msg=text
        }catch{msg=text}
      }
    }catch{}
    const err=Error(msg)
    err.status=r.status
    err.code=code
    throw err
  }
  return stream?r.body.pipeThrough(new TextDecoderStream()):r.json()
}

async function setCartQty(dishId,quantity){
  if(busy)return
  if(!meInfo?.authenticated){
    openAuthModal('signup')
    return
  }
  busy=true
  try{
    await api('add_to_cart',{dish_id:dishId,quantity,mode:'set'})
    approval=''
    thread.querySelectorAll('.bubble nav').forEach(node=>node.remove())
    await refresh()
    showToast(quantity===0?'Item removed from cart':'Cart updated','success')
  }catch(e){
    if(e.code==='AUTH_REQUIRED')openAuthModal('login')
    else showToast(e.message,'error')
  }finally{busy=false}
}

async function clearCartNow(items){
  if(busy)return
  if(!meInfo?.authenticated){openAuthModal('login');return}
  busy=true
  try{
    for(const i of items)await api('add_to_cart',{dish_id:i.id,quantity:0,mode:'set'})
    approval=''
    thread.querySelectorAll('.bubble nav').forEach(node=>node.remove())
    await refresh()
    showToast('Cart cleared','info')
  }catch(e){showToast(e.message,'error')}
  finally{busy=false}
}

function action(parent,label,command,cls=''){
  element(parent,'button',label,cls).onclick=()=>ask(command)
}

for(const name of ['dairy','egg','gluten','peanut','tree_nut','shellfish','soy']){
  const label=element(allergy,'label',name.replace('_',' '))
  const input=document.createElement('input')
  input.type='checkbox'
  input.value=name
  input.name='allergens'
  label.prepend(input)
}

function updateHeaderAuth(){
  const signed=Boolean(meInfo?.authenticated)
  historyBtn.hidden=!signed
  ordersBox.hidden=!signed
  if(signed){
    accountBadge.textContent=meInfo.email||'Signed in'
    accountBadge.hidden=false
    const icon=login.querySelector('svg')
    if(icon)login.replaceChildren(icon,'Sign out')
    else login.textContent='Sign out'
    login.onclick=signOut
  }else{
    accountBadge.hidden=true
    const icon=login.querySelector('svg')
    if(icon)login.replaceChildren(icon,'Sign in')
    else login.textContent='Sign in'
    login.onclick=()=>openAuthModal('login')
  }
}

async function signOut(){
  abortWatchers()
  try{await api('logout',{})}catch{}
  sessionStorage.clear()
  token=''
  meInfo=null
  prefs=null
  approval=''
  currentConvId=''
  guestMessages=[]
  pendingAction=null
  historyPanel.hidden=true
  importBanner.hidden=true
  conflictBanner.hidden=true
  thread.replaceChildren(welcome)
  welcome.hidden=false
  showToast('Signed out. Your account history and cart are safely preserved.','info')
  await boot()
}

async function refresh(){
  meInfo=await api('me')
  prefs=meInfo.profile
  updateHeaderAuth()
  locationText.textContent=prefs.city
  details.textContent=(prefs.address?prefs.address+', ':'')+prefs.city+'\n'+diets[prefs.diet]+' · ₹'+prefs.budget+' budget\n'+(prefs.allergens.length?'Avoid '+prefs.allergens.join(', ').replaceAll('_',' '):'No allergens selected')
  const data=await api('view_cart')
  const total=data.items.reduce((n,i)=>n+i.quantity,0)
  count.textContent=total
  mobileCount.textContent=total
  mobileCount.hidden=total===0
  cart.replaceChildren()
  if(!data.items.length){
    const hint=meInfo.authenticated
      ?'When you pick a dish, you’ll see it here before you order.'
      :'Browse menus freely. Sign in or sign up when you’re ready to add dishes to your cart.'
    cart.innerHTML='<div class="empty"><svg viewBox="0 0 110 110" stroke="#946044" stroke-width="2"><circle cx="55" cy="55" r="52" fill="#fff4e6" stroke="none"/><path d="M31 40H79L84 86H26Z" fill="#ffdbad"/><path d="M43 47V34A12 12 0 0 1 67 34V47M44 62H47M63 62H66M50 70Q55 66 60 70"/><path d="M21 25V35M16 30H26M87 18V32M80 25H94" stroke="#ed9134"/></svg><strong>Your cart is empty</strong><p>'+hint+'</p></div>'
    return
  }
  element(cart,'b',data.items[0].restaurant)
  for(const i of data.items){
    const row=element(cart,'div','')
    element(row,'strong',i.name)
    element(row,'small','Spice '+i.spice_level+'/5 · '+(i.allergens.length?'Contains '+i.allergens.join(', ').replaceAll('_',' '):'No listed allergens'))
    const bar=element(row,'nav','')
    element(bar,'button','−').onclick=()=>setCartQty(i.id,i.quantity-1)
    element(bar,'b',i.quantity)
    element(bar,'button','+').onclick=()=>setCartQty(i.id,i.quantity+1)
    element(bar,'b','₹'+i.price*i.quantity)
  }
  element(cart,'b','Total ₹'+data.total+' · '+data.eta_minutes+' min')
  action(cart,'Review order','preview','primary')
  element(cart,'button','Clear cart').onclick=()=>clearCartNow(data.items)
}

async function loadOrders(){
  if(!meInfo?.authenticated)return
  try{
    const data=await api('orders')
    ordersList.replaceChildren()
    if(!data.orders.length){
      element(ordersList,'small','No past orders yet.')
      return
    }
    for(const o of data.orders.slice(0,5)){
      const card=element(ordersList,'div','','order-card')
      element(card,'strong',`${o.items[0]?.restaurant||'Order'} · ₹${o.total}`)
      const summary=o.items.map(i=>`${i.quantity}× ${i.name}`).join(', ')
      element(card,'div',`${summary}`)
      element(card,'small',`${o.status.replaceAll('_',' ')} · ${formatIST(o.created_at)}`)
    }
  }catch{}
}

async function loadSuggestions(){
  if(!prefs)return
  try{
    const w=document.getElementById('weatherSel')?.value||'clear'
    const data=await api('suggestions?weather='+encodeURIComponent(w))
    ctxLabel.textContent=data.slot_label+' · '+data.weather_label+' ('+data.city+')'
    ctxPicks.replaceChildren()
    for(const d of data.suggestions){
      const b=element(ctxPicks,'button',d.name+' · ₹'+d.price+' · '+d.eta_minutes+'m')
      b.onclick=()=>{
        if(!meInfo?.authenticated){
          openAuthModal('signup',{dish_id:d.id,dish_name:d.name,restaurant_id:d.restaurant_id,restaurant_name:d.restaurant,quantity:1,price:d.price})
        }else{
          ask('order '+d.name+' from '+d.restaurant)
        }
      }
    }
    if(!data.suggestions.length)element(ctxPicks,'small','No open matches for your current profile.')
  }catch{}
}

// ---------- Conversation History (P1.3 - P1.5, P3.2) ----------

async function loadConversationsList(){
  if(!meInfo?.authenticated)return []
  try{
    const data=await api('conversations')
    const convs=data.conversations||[]
    historyList.replaceChildren()
    if(!convs.length){
      element(historyList,'small','No saved conversations yet.')
      return convs
    }
    for(const cv of convs){
      const row=element(historyList,'div','','hist-row'+(cv.id===currentConvId?' active':''))
      const openBtn=element(row,'button','','hist-open')
      element(openBtn,'span',cv.title||'New chat','hist-title')
      element(openBtn,'span',`${cv.message_count} msgs · ${formatIST(cv.updated_at)}`,'hist-meta')
      openBtn.onclick=()=>openConversation(cv.id)
      const delBtn=element(row,'button','✕','hist-del')
      delBtn.setAttribute('aria-label','Delete conversation')
      delBtn.onclick=async e=>{
        e.stopPropagation()
        try{
          await api('conversations/'+encodeURIComponent(cv.id),undefined,'DELETE')
          showToast('Conversation deleted','info')
          if(currentConvId===cv.id){
            currentConvId=''
            sessionStorage.removeItem('convId')
            thread.replaceChildren(welcome)
            welcome.hidden=false
          }
          await loadConversationsList()
        }catch(err){showToast(err.message,'error')}
      }
      historyList.append(row)
    }
    return convs
  }catch(e){
    showToast('Could not load conversation history','error')
    return []
  }
}

async function openConversation(cid){
  if(busy)return
  try{
    const conv=await api('conversations/'+encodeURIComponent(cid))
    currentConvId=conv.id
    sessionStorage.convId=conv.id
    approval=''
    thread.replaceChildren(welcome)
    if(conv.messages&&conv.messages.length){
      welcome.hidden=true
      for(const m of conv.messages){
        const node=bubble('',m.role==='user'?'me':'')
        renderFormatted(node,m.content)
        if(m.created_at)element(node,'span',formatIST(m.created_at),'ts')
      }
    }else{
      welcome.hidden=false
    }
    historyPanel.hidden=true
    await loadConversationsList()
  }catch(e){showToast(e.message,'error')}
}

async function toggleHistoryPanel(force){
  const show=force!==undefined?force:historyPanel.hidden
  historyPanel.hidden=!show
  if(show)await loadConversationsList()
}

async function startNewChat(){
  if(busy)return
  approval=''
  abortWatchers()
  if(window.speechSynthesis)speechSynthesis.cancel()
  if(meInfo?.authenticated){
    try{
      const conv=await api('conversations',{title:'New chat'})
      currentConvId=conv.id
      sessionStorage.convId=conv.id
      await loadConversationsList()
    }catch(e){showToast(e.message,'error')}
  }else{
    guestMessages=[]
    saveGuestMessages()
  }
  thread.replaceChildren(welcome)
  welcome.hidden=false
  historyPanel.hidden=true
}

// ---------- Pending Cart Migration (P1.2) ----------

async function runPendingMigration(conflictResolution=''){
  if(!pendingAction||!meInfo?.authenticated)return
  const act=pendingAction
  try{
    const res=await api('cart/migrate',{
      items:[{dish_id:act.dish_id,quantity:act.quantity||1}],
      idempotency_key:act.idempotency_key||makeId(),
      conflict_resolution:conflictResolution,
    })
    if(res.status==='migrated'){
      savePending(null)
      conflictBanner.hidden=true
      await refresh()
      showToast(`Added ${act.quantity||1} × ${act.dish_name} to your cart!`,'success')
    }else if(res.status==='kept_existing'){
      savePending(null)
      conflictBanner.hidden=true
      await refresh()
      showToast('Kept your existing account cart.','info')
    }else if(res.status==='conflict'){
      conflictText.textContent=res.message
      conflictBanner.hidden=false
      conflictReplaceBtn.onclick=()=>runPendingMigration('replace')
      conflictKeepBtn.onclick=()=>runPendingMigration('keep')
    }else if(res.status==='incompatible'){
      savePending(null)
      conflictBanner.hidden=true
      showToast(res.reason,'error')
      bubble(`Could not add ${act.dish_name}: ${res.reason}`)
    }else{
      savePending(null)
      conflictBanner.hidden=true
    }
  }catch(e){
    showToast(e.message,'error')
  }
}

function offerGuestChatImport(){
  if(!meInfo?.authenticated||!guestMessages.length)return
  const toImport=[...guestMessages]
  const impKey=makeId()
  importText.textContent=`Save your previous guest conversation (${toImport.length} messages) to this account?`
  importBanner.hidden=false
  importSaveBtn.onclick=async()=>{
    importSaveBtn.disabled=true
    try{
      const res=await api('conversations/import',{messages:toImport,idempotency_key:impKey})
      guestMessages=[]
      saveGuestMessages()
      importBanner.hidden=true
      showToast('Guest conversation saved to your account!','success')
      await openConversation(res.id)
    }catch(e){showToast(e.message,'error')}
    finally{importSaveBtn.disabled=false}
  }
  importDismissBtn.onclick=()=>{
    guestMessages=[]
    saveGuestMessages()
    importBanner.hidden=true
  }
}

// ---------- Group Orders ----------

async function openGroupModal(joinId=''){
  groupBody.replaceChildren()
  if(joinId){
    await renderJoinGroup(joinId)
    groupDlg.showModal()
    return
  }
  if(!meInfo?.authenticated){
    openAuthModal('login')
    showToast('Please sign in to host a group order.','info')
    return
  }
  element(groupBody,'h2','Group order')
  if(!activeGroupId){
    element(groupBody,'p','Start a shared order link so friends can add dishes to your cart. Host diet and allergen guardrails stay enforced.')
    const nav=element(groupBody,'nav','')
    element(nav,'button','Close').onclick=()=>groupDlg.close()
    const startBtn=element(nav,'button','Create share link','primary')
    startBtn.onclick=async()=>{
      startBtn.disabled=true
      try{
        const g=await api('group',{})
        activeGroupId=sessionStorage.groupId=g.group_id
        await openGroupModal()
      }catch(e){showToast(e.message,'error')}
      finally{startBtn.disabled=false}
    }
    groupDlg.showModal()
    return
  }
  try{
    const g=await api('group/'+activeGroupId)
    const link=location.origin+'/?group='+g.group_id
    element(groupBody,'p','Share this link with friends in '+g.city+(g.restaurant_name?' ('+g.restaurant_name+')':''))
    const inp=document.createElement('input')
    inp.className='grp-link'
    inp.readOnly=true
    inp.value=link
    groupBody.append(inp)
    const list=element(groupBody,'div','','grp-list')
    if(!g.items.length){
      element(list,'p','No friend items yet. Share the link and click Refresh.')
    }else{
      for(const i of g.items){
        const row=element(list,'div','','grp-row')
        element(row,'span',i.member+': '+i.quantity+' × '+i.name)
        element(row,'b','₹'+i.price*i.quantity)
      }
      element(groupBody,'b','Group total: ₹'+g.total)
    }
    const nav=element(groupBody,'nav','')
    element(nav,'button','Close').onclick=()=>groupDlg.close()
    element(nav,'button','Copy link').onclick=()=>{navigator.clipboard?.writeText(link);showToast('Group link copied!','success')}
    element(nav,'button','Refresh').onclick=()=>openGroupModal()
    if(g.items.length){
      const mergeBtn=element(nav,'button','Import to cart','primary')
      mergeBtn.onclick=async()=>{
        mergeBtn.disabled=true
        try{
          await api('group/'+activeGroupId+'/merge',{})
          activeGroupId='';sessionStorage.removeItem('groupId')
          groupDlg.close()
          await refresh()
          showToast('Group order merged into your cart','success')
          ask('preview')
        }catch(e){showToast(e.message,'error')}
        finally{mergeBtn.disabled=false}
      }
    }
    groupDlg.showModal()
  }catch(e){
    activeGroupId='';sessionStorage.removeItem('groupId')
    showToast(e.message,'error')
  }
}

async function renderJoinGroup(gid,chosenRestaurant=''){
  groupBody.replaceChildren()
  try{
    const g=await api('group/'+gid)
    const m=await api('group/'+gid+'/menu'+(chosenRestaurant?'?restaurant_id='+encodeURIComponent(chosenRestaurant):''))
    element(groupBody,'h2','Join group order · '+g.city)
    element(groupBody,'p','Host rules: '+diets[g.host_diet]+(g.host_allergens.length?' · No '+g.host_allergens.join(', '):''))
    const nameLbl=element(groupBody,'label','Your name')
    const nameInp=document.createElement('input')
    nameInp.placeholder='e.g. Rohan'
    nameInp.value=sessionStorage.guestName||''
    nameLbl.append(nameInp)
    const list=element(groupBody,'div','','grp-list')
    if(m.restaurants&&!m.dishes.length){
      element(groupBody,'strong','Pick a restaurant for the group:')
      for(const r of m.restaurants){
        const row=element(list,'div','','grp-row')
        element(row,'span',r.name+' ('+r.cuisine+' · ★'+r.rating+')')
        const b=element(row,'button','Menu','primary')
        b.onclick=()=>renderJoinGroup(gid,r.id)
      }
    }else{
      element(groupBody,'strong',(m.restaurant?.name||g.restaurant_name)+' menu:')
      for(const d of m.dishes.slice(0,15)){
        const row=element(list,'div','','grp-row')
        element(row,'span',d.name+' · ₹'+d.price)
        const b=element(row,'button','+ Add','primary')
        b.onclick=async()=>{
          const member=nameInp.value.trim()
          if(!member)return showToast('Enter your name first','error')
          sessionStorage.guestName=member
          b.disabled=true
          try{
            await api('group/'+gid+'/add',{member,dish_id:d.id,quantity:1})
            showToast('Added to group order','success')
            await renderJoinGroup(gid,m.restaurant?.id||chosenRestaurant)
          }catch(e){showToast(e.message,'error')}
          finally{b.disabled=false}
        }
      }
    }
    if(g.items.length){
      element(groupBody,'b','Current group items (₹'+g.total+'):')
      for(const i of g.items)element(groupBody,'small',i.member+': '+i.quantity+' × '+i.name+' (₹'+i.price*i.quantity+')')
    }
    const nav=element(groupBody,'nav','')
    element(nav,'button','Done').onclick=()=>groupDlg.close()
  }catch(e){
    element(groupBody,'p',e.message)
    element(groupBody,'button','Close').onclick=()=>groupDlg.close()
  }
}

// ---------- Profile & Auth Forms ----------

function settings(){
  if(!prefs)return
  for(const k in prefs)if(k!=='allergens'&&edit.elements[k])edit.elements[k].value=prefs[k]??''
  for(const box of allergy.querySelectorAll('input'))box.checked=prefs.allergens.includes(box.value)
  profile.showModal()
}

edit.onsubmit=async e=>{
  e.preventDefault()
  savePrefsBtn.disabled=true
  const f=new FormData(edit), p=Object.fromEntries(f)
  p.allergens=f.getAll('allergens')
  p.budget=Number(p.budget)
  for(const k of ['lat','lng'])p[k]=p[k]===''?null:Number(p[k])
  try{
    await api('profile',p,'PUT')
    approval=''
    thread.querySelectorAll('.bubble nav').forEach(node=>node.remove())
    await refresh()
    await loadSuggestions()
    profile.close()
    showToast('Preferences saved','success')
  }catch(e){showToast(e.message,'error')}
  finally{savePrefsBtn.disabled=false}
}

auth.onsubmit=async e=>{
  e.preventDefault()
  authError.hidden=true
  authSubmitBtn.disabled=true
  authSubmitBtn.textContent=authMode==='signup'?'Creating account…':'Signing in…'
  const body=Object.fromEntries(new FormData(auth))
  if(authMode==='signup'&&prefs)body.profile=prefs
  try{
    const res=await api(authMode,body)
    token=sessionStorage.token=res.token
    currentConvId=''
    sessionStorage.removeItem('convId')
    account.close()
    auth.reset()
    await refresh()
    await loadSuggestions()
    await loadOrders()
    showToast(authMode==='signup'?'Welcome to Twiggy Genie!':'Signed in successfully','success')
    // Restore previous conversations for returning users
    const convs=await loadConversationsList()
    if(convs.length){
      await openConversation(convs[0].id)
    }else{
      thread.replaceChildren(welcome)
      welcome.hidden=false
    }
    // Resume pending cart action if guest tried to add a dish
    if(pendingAction){
      await runPendingMigration()
    }
    // Offer explicit import of guest conversation if one existed
    if(guestMessages.length){
      offerGuestChatImport()
    }
  }catch(e){
    authError.textContent=e.message
    authError.hidden=false
  }finally{
    authSubmitBtn.disabled=false
    authSubmitBtn.textContent=authMode==='signup'?'Create account':'Sign in'
  }
}

function bubble(text,cls=''){
  welcome.hidden=true
  const node=element(thread,'div',text,'bubble '+cls)
  thread.scrollTop=thread.scrollHeight
  return node
}

// ---------- Live Order Tracking via SSE with Polling Fallback (P2.4) ----------

async function watch(id,controller=new AbortController()){
  watchers.add(controller)
  let last='PLACED'
  let sseAttempts=0
  const maxSseRetries=3

  const handleUpdate=o=>{
    if(o.status!==last){
      last=o.status
      bubble(`Order ${id} · ${o.status.replaceAll('_',' ').toLowerCase()}`)
      loadOrders()
    }
    return last==='DELIVERED'||last==='CANCELLED'
  }

  try{
    while(!controller.signal.aborted&&sseAttempts<maxSseRetries){
      try{
        const headers={Accept:'text/event-stream'}
        if(token)headers.Authorization='Bearer '+token
        const r=await fetch('/api/events/'+encodeURIComponent(id),{headers,signal:controller.signal})
        if(r.status===401){
          showToast('Session expired during order tracking. Sign in to track.','error')
          return
        }
        if(!r.ok)throw Error(`HTTP ${r.status}`)
        const reader=r.body.pipeThrough(new TextDecoderStream()).getReader()
        let buf=''
        try{
          while(true){
            const {value,done}=await reader.read()
            if(done)break
            buf+=value
            const chunks=buf.split('\n\n')
            buf=chunks.pop()
            for(const chunk of chunks){
              for(const line of chunk.split('\n')){
                if(line.startsWith('data: ')){
                  const o=JSON.parse(line.slice(6))
                  if(handleUpdate(o))return
                }
              }
            }
          }
        }finally{reader.releaseLock()}
        if(last==='DELIVERED'||last==='CANCELLED')return
      }catch(err){
        if(controller.signal.aborted||err?.name==='AbortError')return
        sseAttempts++
        await new Promise(res=>setTimeout(res,1000*sseAttempts))
      }
    }
    // Fallback to polling if SSE disconnects repeatedly
    while(!controller.signal.aborted){
      await new Promise((res,rej)=>{
        const t=setTimeout(res,5000)
        controller.signal.addEventListener('abort',()=>{clearTimeout(t);rej(new DOMException('Aborted','AbortError'))},{once:true})
      })
      const o=await api('track_order?order_id='+encodeURIComponent(id),undefined,'GET',false,controller.signal)
      if(handleUpdate(o))break
    }
  }finally{watchers.delete(controller)}
}

// ---------- Chat Streaming ----------

async function ask(message){
  if(busy||!message.trim()||!prefs)return
  thread.querySelectorAll('.bubble nav').forEach(node=>node.remove())
  busy=true
  send.disabled=true
  document.body.classList.remove('open')
  msg.value=''
  bubble(message,'me')
  if(!meInfo?.authenticated){
    guestMessages.push({role:'user',content:message,created_at:new Date().toISOString()})
    saveGuestMessages()
  }
  const trace=element(thread,'details','','trace')
  const title=element(trace,'summary','Checking…')
  const reply=bubble('')
  let replyRaw=''
  const calls=[]
  const clientMsgId=makeId()
  try{
    const payload={message,approval,conversation_id:meInfo?.authenticated?currentConvId:'',client_msg_id:clientMsgId}
    const body=await api('chat',payload,'POST',true)
    approval=''
    const reader=body.getReader()
    let buffer=''
    try{
      while(true){
        const {value,done}=await reader.read()
        if(done)break
        buffer+=value
        const rows=buffer.split('\n')
        buffer=rows.pop()
        for(const row of rows){
          if(!row.trim())continue
          const event=JSON.parse(row)
          if(event.tool){
            calls.push(event.tool.replaceAll('_',' '))
            title.textContent=calls.join(' → ')
            element(trace,'div',event.tool+' '+JSON.stringify(event.args))
          }
          if(event.text){replyRaw+=event.text;renderFormatted(reply,replyRaw)}
          if(event.done){
            if(!calls.length)trace.remove()
            if(event.conversation_id&&meInfo?.authenticated){
              currentConvId=event.conversation_id
              sessionStorage.convId=event.conversation_id
            }
            if(!meInfo?.authenticated&&replyRaw){
              guestMessages.push({role:'assistant',content:replyRaw,created_at:new Date().toISOString()})
              saveGuestMessages()
            }
            if(speak.checked&&window.speechSynthesis){
              speechSynthesis.cancel()
              speechSynthesis.speak(new SpeechSynthesisUtterance(reply.textContent))
            }
            if(event.result?.auth_required){
              openAuthModal('signup',event.result.pending_action||null)
            }
            approval=event.result?.confirmation_id||''
            if(approval){
              const bar=element(reply,'nav','')
              action(bar,'No','no')
              action(bar,'Yes, confirm','yes','primary')
              bar.onclick=e=>{if(e.target.closest('button'))bar.remove()}
            }
            if(event.result?.status==='PLACED'&&calls.includes('place order')){
              showToast(`Order ${event.result.order_id} placed!`,'success')
              loadOrders()
              const ctrl=new AbortController()
              watch(event.result.order_id,ctrl).catch(err=>{
                if(err?.name!=='AbortError'&&!ctrl.signal.aborted)bubble('Live updates disconnected. Type track for status.')
              })
            }
          }
          thread.scrollTop=thread.scrollHeight
        }
      }
    }finally{reader.releaseLock()}
    await refresh()
    if(meInfo?.authenticated)await loadConversationsList()
  }catch(e){
    if(!calls.length)trace.remove()
    reply.textContent=e.message
    showToast(e.message,'error')
  }finally{busy=false;send.disabled=false;msg.focus()}
}

composer.onsubmit=e=>{e.preventDefault();ask(msg.value)}

voice.onclick=()=>{
  if(recognition){recognition.stop();return}
  const Speech=window.SpeechRecognition||window.webkitSpeechRecognition
  if(!Speech)return showToast('Speech recognition is unavailable in this browser.','error')
  const rec=new Speech()
  recognition=rec
  rec.lang=document.getElementById('voiceLang')?.value||'en-IN'
  rec.onresult=e=>{msg.value=e.results[0][0].transcript;msg.focus()}
  rec.onend=()=>{if(recognition===rec)recognition=null;voice.style.color=''}
  rec.onerror=e=>{
    if(recognition===rec)recognition=null
    voice.style.color=''
    if(e.error!=='aborted')showToast('Voice input unavailable: '+e.error,'error')
  }
  try{
    rec.start()
    voice.style.color='red'
  }catch(e){
    recognition=null
    voice.style.color=''
    showToast('Voice input unavailable: '+e.message,'error')
  }
}

async function boot(){
  if(!token){
    const g=await api('guest/session',{})
    token=sessionStorage.token=g.token
  }
  try{
    await refresh()
  }catch(e){
    if(e.status===401||String(e.message).includes('sign in')){
      sessionStorage.removeItem('token')
      sessionStorage.removeItem('convId')
      const g=await api('guest/session',{})
      token=sessionStorage.token=g.token
      await refresh()
    }else{throw e}
  }
  await loadSuggestions()
  if(meInfo?.authenticated){
    await loadOrders()
    const convs=await loadConversationsList()
    if(currentConvId&&convs.some(c=>c.id===currentConvId)){
      await openConversation(currentConvId)
    }else if(convs.length){
      await openConversation(convs[0].id)
    }
  }
  const joinId=new URLSearchParams(location.search).get('group')
  if(joinId)await openGroupModal(joinId)
}

boot().catch(e=>{
  showToast(e.message+'. Reload to try again.','error')
  bubble(e.message+'. Reload to try again.')
})
