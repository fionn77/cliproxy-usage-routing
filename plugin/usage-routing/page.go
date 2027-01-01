package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"html/template"
	"os"
	"strings"
	"time"
)

// status mirrors the display-ready file written by usage_controller/status_page.py.
type status struct {
	At                  string       `json:"at"`
	Updated             string       `json:"updated"`
	UsageCheckedAt      string       `json:"usage_checked_at"`
	SettingsSource      string       `json:"settings_source"`
	PendingLimitFields  string       `json:"pending_limit_fields"`
	RefreshSeconds      int          `json:"refresh_seconds"`
	ConfigJSON          string       `json:"config_json"`
	UsageRefreshRequest int64        `json:"usage_refresh_request"`
	Options             []option     `json:"options"`
	LimitsURL           string       `json:"limits_url"`
	LimitFields         []limitField `json:"limit_fields"`
	Providers           []provider   `json:"providers"`
	Errors              []string     `json:"errors"`
}

type option struct {
	Field   string          `json:"field"`
	Label   string          `json:"label"`
	On      bool            `json:"on"`
	Detail  string          `json:"detail"`
	Inputs  []optionInput   `json:"inputs"`
	Sources []optionSources `json:"sources"`
	Note    string          `json:"note"`
	Start   *startRule      `json:"start"`
}

// startRule is when 5-hour windows are started: idle or daily at a time.
type startRule struct {
	When string `json:"when"`
	Time string `json:"time"`
}

// optionSources lists the sites a rule reads for one provider, e.g. the
// reset trackers; Off when that provider is not being checked.
type optionSources struct {
	Provider string `json:"provider"`
	Off      bool   `json:"off"`
	Sites    []struct {
		Name string `json:"name"`
		URL  string `json:"url"`
	} `json:"sites"`
}

// optionInput is a number field inside a rule's sentence, e.g. the 5-hour
// headroom percentage, saved to the plugin config field of the same name.
type optionInput struct {
	Before  string `json:"before"`
	Field   string `json:"field"`
	Value   int    `json:"value"`
	Min     int    `json:"min"`
	Max     int    `json:"max"`
	After   string `json:"after"`
	Default int    `json:"default"`
}

// limitField names the Plugins-page fields for one account's limit.
type limitField struct {
	Account string `json:"account"`
	Switch  string `json:"switch"`
	Pct     string `json:"pct"`
	Pace    string `json:"pace"`
	PacePct string `json:"pace_pct"`
	Until   string `json:"until"`
}

type provider struct {
	Name              string      `json:"name"`
	Preferred         string      `json:"preferred"`
	Summary           string      `json:"summary"`
	Accounts          []account   `json:"accounts"`
	FirstChoiceField  string      `json:"first_choice_field"`
	WeeklyChoiceField string      `json:"weekly_choice_field"`
	FirstChoice       string      `json:"first_choice"`
	Choices           []string    `json:"choices"`
	ManualOrder       bool        `json:"manual_order"`
	OrderMode         string      `json:"order_mode"` // strict | preferred
	OrderModeField    string      `json:"order_mode_field"`
	ExampleFirst      string      `json:"example_first"` // names for the Strict/Preferred hover examples
	ExampleOther      string      `json:"example_other"`
	Orders            []orderList `json:"orders"`
	ResetWatch        *watchView  `json:"reset_watch"`
	LimitBlock        *limitBlock `json:"limit_block"`
	Only              onlyView    `json:"only"`
}

// onlyView is a provider's Use only setting: Account empty while it is off;
// Mode open (until switched off), used-up or time.
type onlyView struct {
	Field      string `json:"field"`
	UntilField string `json:"until_field"`
	Account    string `json:"account"`
	Mode       string `json:"mode"`
	Until      string `json:"until"`
	UntilText  string `json:"until_text"`
}

// watchView is a provider's reset watch line, shown only for what is still to
// come: an announced reset (State "announced") or every source down ("down").
// Times are ISO for the page script to show in the viewer's zone; *Text is
// the server's.
type watchView struct {
	State        string        `json:"state"` // announced | down | degraded | quiet (not shown)
	Label        string        `json:"label"`
	At           string        `json:"at"`
	AtText       string        `json:"at_text"`
	Text         string        `json:"text"`
	URL          string        `json:"url"`
	Effect       string        `json:"effect"`
	Expected     string        `json:"expected"`
	ExpectedText string        `json:"expected_text"`
	Countdown    string        `json:"countdown"`
	Warning      string        `json:"warning"`
	Sources      []watchSource `json:"sources"`
}

type watchSource struct {
	Name  string `json:"name"`
	State string `json:"state"` // ok | failing | down | waiting
	Title string `json:"title"`
}

// orderList is one of a provider's two orders (5-hour, weekly) as places;
// accounts in one place share it.
type orderList struct {
	Label string        `json:"label"`
	Field string        `json:"field"`
	Tiers [][]orderItem `json:"tiers"`
}

type orderItem struct {
	Account string `json:"account"`
	Chosen  bool   `json:"chosen"`
	State   string `json:"state"`
}

type account struct {
	Account   string       `json:"account"`
	Preferred bool         `json:"preferred"`
	Enabled   bool         `json:"enabled"`
	Stopped   bool         `json:"stopped"`
	BackAt    string       `json:"stopped_until"`
	OnlyHeld  bool         `json:"only_held"`
	Limit     string       `json:"limit"`
	LimitPct  *float64     `json:"limit_pct"`
	FiveLimit limitControl `json:"five_limit"`
	WeekLimit limitControl `json:"week_limit"`
	Priority  string       `json:"priority"`
	Rank      string       `json:"rank"`
	Position  int          `json:"position"`
	Class     string       `json:"class"`
	FiveLeft  string       `json:"five_left"`
	FiveReset string       `json:"five_reset"`
	WeekLeft  string       `json:"week_left"`
	WeekReset string       `json:"week_reset"`
	FivePct   *float64     `json:"five_pct"`
	WeekPct   *float64     `json:"week_pct"`
	FiveISO   string       `json:"five_reset_iso"`
	WeekISO   string       `json:"week_reset_iso"`
	FiveAt    string       `json:"five_at"`
	FiveIn    string       `json:"five_in"`
	WeekAt    string       `json:"week_at"`
	WeekIn    string       `json:"week_in"`
	FivePace  paceView     `json:"five_pace"`
	WeekPace  paceView     `json:"week_pace"`
	Score     string       `json:"score"`
	Reasons   []string     `json:"reasons"`
	Note      string       `json:"note"`
	Access    string       `json:"access"`
	Banked    *bankedView  `json:"banked"`
	Enable    *enableView  `json:"enable"`
}

// enableView is the outcome of the last Enable (button or enable-account):
// the controller turns the account on, checks access and says what happened.
type enableView struct {
	Result string `json:"result"`
	OK     bool   `json:"ok"`
	Nonce  string `json:"nonce"`
}

// bankedView is an account's banked resets (resets you apply yourself): the
// count, expiry, whether Use works now (else why not) and the last outcome.
type bankedView struct {
	Available   int    `json:"available"`
	Usable      bool   `json:"usable"`
	Why         string `json:"why"`
	Expires     string `json:"expires"`
	ExpiresText string `json:"expires_text"`
	Result      string `json:"result"`
	Spent       bool   `json:"spent"`
	Nonce       string `json:"nonce"`
}

type paceView struct {
	State    string   `json:"state"`
	Label    string   `json:"label"`
	TimeLeft *float64 `json:"time_left"`
}

// Each usage window has its own saved limit and dashboard fields.
type limitControl struct {
	Field      string `json:"field"`
	PctField   string `json:"pct_field"`
	On         bool   `json:"on"`
	Value      int    `json:"value"`
	PaceField  string `json:"pace_field"`
	Pace       bool   `json:"pace"`
	PacePctFld string `json:"pace_pct_field"`
	PacePct    int    `json:"pace_pct"`
	UntilField string `json:"until_field"`
	Until      string `json:"until"`
	UntilText  string `json:"until_text"`
	Full       bool   `json:"full"`
}

type view struct {
	Status  *status
	Problem string
	Stale   bool
}

const staleAfter = 15 * time.Minute

// paceTolerance matches the controller's PACE_TOLERANCE_PCT: points over an
// even pace before an account counts as over pace (and a pace limit stops it).
const paceTolerance = 5

// dict builds the argument map for the meter sub-template.
func dict(kv ...any) map[string]any {
	m := make(map[string]any, len(kv)/2)
	for i := 0; i+1 < len(kv); i += 2 {
		m[kv[i].(string)] = kv[i+1]
	}
	return m
}

// join makes comma-separated lists for data attributes.
func join(items []string) string { return strings.Join(items, ",") }

func inc(i int) int { return i + 1 }

// siteCount is the number of sites a rule lists across its providers.
func siteCount(groups []optionSources) int {
	n := 0
	for _, g := range groups {
		n += len(g.Sites)
	}
	return n
}

// floor is the % left at which an account is switched off in a window: its
// fixed limit or, while it keeps to pace, the pace floor if that is higher.
func floor(l limitControl, p paceView) int {
	f := 0
	if l.On {
		f = l.Value
	}
	if l.Pace && l.Until == "" && p.TimeLeft != nil {
		f = max(f, width(p.TimeLeft)-l.PacePct)
	}
	return f
}

// reserve is the part of the fill below that floor: allowance the account
// cannot use.
func reserve(w, floor int) int { return max(0, min(w, floor)) }

func sub(a, b int) int { return a - b }

// width turns a remaining percentage into a bar width; -1 means unknown.
func width(p *float64) int {
	if p == nil {
		return -1
	}
	v := int(*p + 0.5)
	if v < 0 {
		return 0
	}
	if v > 100 {
		return 100
	}
	return v
}

// pageScript enables the inline editors. It saves through the proxy's own
// Management API (PATCH plugins.configs.usage-routing), signed with the key the
// dashboard already holds in this browser, or one typed into the page (kept in
// sessionStorage for the tab). The page itself stays unauthenticated and
// read-only without a key. The dashboard obfuscates its stored login with the
// XOR scheme below; if a dashboard update changes it, the page asks for the key.
// Undo/redo: each settings save remembers the values it replaced (from the
// page's config); kept per browser tab. Requests (usage refresh, banked
// resets, renames) are not undoable. No JS comments inside: html/template
// strips them, and the CSP hash covers the script as written.
const pageScript = `(function(){
var themeMedia=matchMedia('(prefers-color-scheme: dark)'),themeHost=null;
try{if(parent!==window){themeHost=parent.document.documentElement;}}catch(e){}
function syncTheme(){var dark=themeHost?themeHost.getAttribute('data-theme')==='dark':themeMedia.matches;
document.documentElement.dataset.theme=dark?'dark':'light';}
syncTheme();themeMedia.addEventListener('change',syncTheme);
if(themeHost){new MutationObserver(syncTheme).observe(themeHost,{attributes:true,attributeFilter:['data-theme']});}
var API='/v8/management/config/plugins/configs/usage-routing',KEY='usage-routing-key';
var msg=document.getElementById('msg'),keyForm=document.getElementById('keyform');
var pending=null,busy=0,refreshing=false,timer=null,wired=new WeakMap(),revision=0,confirming=0,drag=null;
var intervalSelect=document.getElementById('refresh-interval'),refreshNote=document.getElementById('refresh-note');
var interval=Number(intervalSelect.dataset.seconds);
intervalSelect.value=String(interval);intervalSelect.disabled=false;
function editing(){return !!document.querySelector('form.limit[data-dirty=true],form.setting[data-dirty=true],form.rename:not([hidden]),details.only-pick[open]');}
function canRefresh(confirmed){return !document.hidden&&!editing()&&!busy&&!drag&&keyForm.hidden&&!document.querySelector(confirmed?'input:focus':'input:focus,select:focus');}
function nodeKey(n){return n.nodeType===1?(n.id||n.getAttribute('data-key')||''):'';}
function sameNode(a,b){return a&&a.nodeType===b.nodeType&&a.nodeName===b.nodeName&&nodeKey(a)===nodeKey(b);}
function patch(current,next){
if(current.nodeType!==1){if(current.nodeValue!==next.nodeValue){current.nodeValue=next.nodeValue;}return;}
Array.from(current.attributes).forEach(function(a){if(!(current.tagName==='DETAILS'&&a.name==='open')&&!next.hasAttribute(a.name)){current.removeAttribute(a.name);}});
Array.from(next.attributes).forEach(function(a){if(!(current.tagName==='DETAILS'&&a.name==='open')&&current.getAttribute(a.name)!==a.value){current.setAttribute(a.name,a.value);}});
if(current.tagName==='INPUT'){current.value=next.value;current.checked=next.checked;}
var cursor=current.firstChild;
Array.from(next.childNodes).forEach(function(child){var match=cursor;
if(!sameNode(match,child)){match=nodeKey(child)?Array.from(current.childNodes).find(function(n){return sameNode(n,child);}):null;
if(!match){match=child.cloneNode(true);}current.insertBefore(match,cursor);}
patch(match,child);cursor=match.nextSibling;});
while(cursor){var following=cursor.nextSibling;current.removeChild(cursor);cursor=following;}
if(current.tagName==='SELECT'){current.value=next.value;}
}
var zoneFmt=null;try{zoneFmt={day:new Intl.DateTimeFormat('en-GB',{weekday:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}),
clock:new Intl.DateTimeFormat('en-GB',{hour:'2-digit',minute:'2-digit',hourCycle:'h23'}),
dnum:new Intl.DateTimeFormat('en-US',{day:'numeric'}),mon:new Intl.DateTimeFormat('en-US',{month:'short'}),key:new Intl.DateTimeFormat('en-CA',{year:'numeric',month:'2-digit',day:'2-digit'}),
stamp:new Intl.DateTimeFormat('en-GB',{weekday:'short',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}),
full:new Intl.DateTimeFormat('en-GB',{dateStyle:'full',timeStyle:'long'})};}catch(e){}
function left(ms){var m=Math.floor(ms/6e4);if(m<=0){return 'due now';}var d=Math.floor(m/1440),h=Math.floor(m/60)%24;m%=60;
return 'in '+(d?d+' d'+(h?' '+h+' h':''):h?h+' h'+(m?' '+m+' min':''):m+' min');}
function localize(root){if(!zoneFmt){return;}var now=new Date();
root.querySelectorAll('time[data-f]').forEach(function(t){var at=new Date(t.getAttribute('datetime'));if(isNaN(at)){return;}var f=t.dataset.f,text;
if(f==='moment'){var days=Math.abs(now-at)/864e5;text=zoneFmt.key.format(at)===zoneFmt.key.format(now)?zoneFmt.clock.format(at):days<6?zoneFmt.day.format(at):zoneFmt.dnum.format(at)+' '+zoneFmt.mon.format(at);}
else if(f==='until'){text=left(at-now);}
else if(f==='stamp'){text=zoneFmt.stamp.format(at).replace(/,/g,'');}else{text=zoneFmt.day.format(at);}
text=text.replace(/,/g,'');if(t.textContent!==text){t.textContent=text;}var title=zoneFmt.full.format(at);if(t.title!==title){t.title=title;}});}
function schedule(){clearTimeout(timer);timer=setTimeout(function(){refresh().finally(schedule);},1000);}
async function refresh(expected){
if(refreshing||(!expected&&(!canRefresh()||confirming))){return false;}refreshing=true;var startedRevision=revision;
var abort=new AbortController(),timeout=setTimeout(function(){abort.abort();},15000);
try{var response=await fetch(location.href,{cache:'no-store',credentials:'omit',signal:abort.signal});
if(!response.ok){throw new Error('HTTP '+response.status);}
var next=new DOMParser().parseFromString(await response.text(),'text/html');
var content=next.getElementById('status-content'),updated=next.getElementById('updated');
if(!content||!updated){throw new Error('Unexpected response');}
var config=JSON.parse(content.dataset.config||'{}');
if(expected&&JSON.parse(content.dataset.pendingLimits||'[]').some(function(k){return Object.prototype.hasOwnProperty.call(expected,k);})){return false;}
if(expected&&expected.rename_account&&!content.querySelector('section[data-key="'+CSS.escape(expected.rename_account.split('>')[1])+'"]')){return false;}
if(expected&&expected.banked_reset_request&&!content.querySelector('[data-banked-nonce="'+CSS.escape(expected.banked_reset_request.split('>')[1])+'"]')){return false;}
var sw=expected&&(expected.enable_account_request||expected.disable_account_request);
if(sw&&!content.querySelector('[data-enable-nonce="'+CSS.escape(sw.split('>')[1])+'"]')){return false;}
if(expected&&(!Object.keys(expected).every(function(k){return k==='rename_account'||k==='banked_reset_request'||k==='enable_account_request'||k==='disable_account_request'||config[k]===expected[k];})||Number(content.dataset.applyErrors)>0||
(expected.usage_refresh_request&&Number(content.dataset.pollRequest)!==expected.usage_refresh_request))){return false;}
if(revision!==startedRevision){return false;}if(!canRefresh(expected)){return !!expected;}
localize(content);localize(updated);patch(document.getElementById('status-content'),content);patch(document.getElementById('updated'),updated);wireEditors();
interval=Number(config.usage_refresh_seconds===undefined?60:config.usage_refresh_seconds);intervalSelect.value=String(interval);refreshNote.textContent='';return true;
}catch(e){refreshNote.textContent='Could not update. Showing the last available data.';}
finally{clearTimeout(timeout);refreshing=false;}}
intervalSelect.addEventListener('change',function(){var values={usage_refresh_seconds:Number(intervalSelect.value)};
save(values,function(){interval=values.usage_refresh_seconds;});});
document.getElementById('refresh-now').addEventListener('click',function(){save({usage_refresh_request:Date.now()});});
document.addEventListener('visibilitychange',function(){if(!document.hidden&&interval){refresh().finally(schedule);}});
function say(t,bad){msg.textContent=t;msg.className='msg'+(bad?' bad':'');msg.hidden=!t;}
function dashKey(){try{var raw=localStorage.getItem('cli-proxy-auth');if(!raw)return null;var txt=raw;
if(raw.indexOf('enc::v1::')===0){var k=new TextEncoder().encode('cli-proxy-api-webui::secure-storage|'+location.host+'|'+navigator.userAgent);
var b=atob(raw.slice(9)),o=new Uint8Array(b.length);for(var i=0;i<b.length;i++){o[i]=b.charCodeAt(i)^k[i%k.length];}txt=new TextDecoder().decode(o);}
var s=JSON.parse(txt);return (s&&s.state&&s.state.managementKey)||null;}catch(e){return null;}}
function key(){return sessionStorage.getItem(KEY)||dashKey();}
function askKey(note){keyForm.hidden=false;say(note||'Enter the management key to save changes.',!!note);keyForm.querySelector('input').focus();}
var EDITS_KEY='usage-routing-edits',ONCE={usage_refresh_request:1,banked_reset_request:1,rename_account:1,enable_account_request:1,disable_account_request:1};
var undoBtn=document.getElementById('undo'),redoBtn=document.getElementById('redo'),edits=loadEdits();
function loadEdits(){try{var h=JSON.parse(sessionStorage.getItem(EDITS_KEY)||'');if(h&&Array.isArray(h.undo)&&Array.isArray(h.redo)){return h;}}catch(e){}return {undo:[],redo:[]};}
function currentConfig(){try{return JSON.parse(document.getElementById('status-content').dataset.config||'{}');}catch(e){return {};}}
var NAMES={controller:'Controller',usage_refresh_seconds:'Usage updates',expiring_weekly_first:'Expiring weekly first',five_hour_headroom:'5-hour headroom',
five_hour_min_remaining_pct:'5-hour headroom %',five_hour_reset_grace_minutes:'5-hour headroom grace',anti_flapping:'Anti-flapping',anti_flapping_margin_pct:'Anti-flapping margin',
anti_flapping_min_interval_minutes:'Anti-flapping interval',session_hold:'Conversation hold',session_hold_minutes:'Conversation hold minutes',reset_overrides:'Reset overrides',reset_watch:'Reset watch',reset_watch_spend_reserve:'Spend held-back usage',banked_auto_use:'Use banked resets before they expire',start_windows:'Start 5-hour windows',start_windows_when:'When 5-hour windows start',start_windows_time:'Time to start 5-hour windows',
reset_watch_codex_minutes:'Reset watch: Codex checks',reset_watch_claude_minutes:'Reset watch: Claude checks'};
function cap(t){return t.charAt(0).toUpperCase()+t.slice(1);}
function describe(values){var f=Object.keys(values),m;
if(f.length===2&&/^first_choice_/.test(f[0])&&/^weekly_choice_/.test(f[1])&&!values[f[0]]&&!values[f[1]]){return cap(f[0].slice(13))+': automatic order';}
return f.map(function(k){
if((m=/^only_(.+?)(_until)?$/.exec(k))){return cap(m[1])+': use only';}
if((m=/^order_mode_(.+)$/.exec(k))){return cap(m[1])+' order: '+cap(String(values[k]));}
if((m=/^first_choice_(.+)$/.exec(k))){return cap(m[1])+' 5-hour order';}
if((m=/^weekly_choice_(.+)$/.exec(k))){return cap(m[1])+' weekly order';}
if((m=/^limit_(.+?)_(five_hour|weekly)(_pct|_pace|_pace_pct|_pace_until)?$/.exec(k))){return m[1].replace(/_/g,'-')+' '+(m[2]==='five_hour'?'5-hour':'weekly')+({_pace:' pace',_pace_pct:' pace points',_pace_until:' spend until'}[m[3]]||' limit');}
return NAMES[k]||cap(k.replace(/_/g,' '));}).filter(function(t,i,a){return a.indexOf(t)===i;}).join(', ');}
function showEdits(){var u=edits.undo[edits.undo.length-1],r=edits.redo[edits.redo.length-1];
undoBtn.disabled=!u;redoBtn.disabled=!r;undoBtn.title=u?'Undo: '+u.label+' (Ctrl+Z)':'Nothing to undo';redoBtn.title=r?'Redo: '+r.label+' (Ctrl+Shift+Z)':'Nothing to redo';
try{sessionStorage.setItem(EDITS_KEY,JSON.stringify(edits));}catch(e){}}
function remember(values,mode){if(mode==='undo'){edits.redo.push(edits.undo.pop());}else if(mode==='redo'){edits.undo.push(edits.redo.pop());}
else{var cfg=currentConfig(),before={},changed=false;
for(var f in values){if(ONCE[f]||!(f in cfg)){return;}before[f]=cfg[f];if(String(cfg[f])!==String(values[f])){changed=true;}}
if(!changed){return;}edits.undo.push({label:describe(values),before:before,after:values});edits.undo=edits.undo.slice(-50);edits.redo=[];}
showEdits();}
function step(mode){var stack=mode==='undo'?edits.undo:edits.redo,entry=stack[stack.length-1];if(!entry||busy){return;}
save(mode==='undo'?entry.before:entry.after,null,mode);}
undoBtn.addEventListener('click',function(){step('undo');});redoBtn.addEventListener('click',function(){step('redo');});
document.addEventListener('keydown',function(e){if(!(e.ctrlKey||e.metaKey)||e.altKey||/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)||!keyForm.hidden){return;}
var k=e.key.toLowerCase();if(k==='z'&&!e.shiftKey){e.preventDefault();step('undo');}else if(k==='y'||(k==='z'&&e.shiftKey)){e.preventDefault();step('redo');}});
showEdits();
function save(values,done,mode){var k=key();if(!k){pending={values:values,done:done,mode:mode};askKey();return;}
busy++;var savedRevision=++revision;say(mode==='undo'?'Undoing...':mode==='redo'?'Redoing...':'Saving...');
fetch(API,{method:'PATCH',credentials:'omit',headers:{'Authorization':'Bearer '+k,'Content-Type':'application/json'},body:JSON.stringify(values)}).then(function(r){
busy--;if(r.status===401||r.status===403){sessionStorage.removeItem(KEY);pending={values:values,done:done,mode:mode};askKey('The management key was rejected. Enter it to save.');return;}
if(!r.ok){say('Save failed: HTTP '+r.status,true);return;}
remember(values,mode);if(revision!==savedRevision){return;}if(done){done();}say((mode==='undo'?'Undone':mode==='redo'?'Redone':'Saved')+'. Applying…');confirmApplied(values,savedRevision);
},function(e){busy--;say('Save failed: '+e.message,true);});}
async function confirmApplied(values,savedRevision){confirming++;var banked=values.banked_reset_request,enable=values.enable_account_request||values.disable_account_request,until=Date.now()+(banked||enable?60000:15000);
try{while(revision===savedRevision&&Date.now()<until){if(await refresh(values)){if(revision===savedRevision){
var out=banked&&document.querySelector('[data-banked-nonce="'+CSS.escape(banked.split('>')[1])+'"] .bresult'),en=enable&&document.querySelector('[data-enable-nonce="'+CSS.escape(enable.split('>')[1])+'"]');
if(en){say(en.dataset.key+': '+en.dataset.enableResult,en.dataset.enableOk!=='true');}else{say(out?out.textContent:'Saved and applied.',!!out&&!out.classList.contains('spent'));}}return;}await new Promise(function(resolve){setTimeout(resolve,150);});}
if(revision===savedRevision){say('Saved. Waiting for the controller; check the status below.',true);}}
finally{confirming--;}}
keyForm.addEventListener('submit',function(e){e.preventDefault();var v=keyForm.querySelector('input').value.trim();if(!v){return;}
sessionStorage.setItem(KEY,v);keyForm.hidden=true;keyForm.reset();if(pending){var p=pending;pending=null;save(p.values,p.done,p.mode);}});
function tiersOf(list){return Array.from(list.querySelectorAll('.tier'));}
function chipsOf(tier){return Array.from(tier.querySelectorAll('.chip'));}
function orderValue(list){var ok=(list.closest('.orders').dataset.choices||'').split(',').filter(Boolean);
return tiersOf(list).map(function(t){return chipsOf(t).map(function(c){return c.dataset.account;}).filter(function(a){return ok.indexOf(a)>=0;}).join('=');}).filter(Boolean).join(',');}
function saveList(list){var v={};v[list.dataset.orderField]=orderValue(list);save(v);}
function renumberTiers(list){tiersOf(list).forEach(function(t,i){t.querySelector('.place').textContent=String(i+1);t.classList.toggle('shared',chipsOf(t).length>1);});}
function moveChip(list,chip,to){var from=chip.closest('.tier'),tiers=tiersOf(list);
if(to.join!==undefined){tiers[to.join].querySelector('.chips').appendChild(chip);}
else{var t=document.createElement('div'),n=document.createElement('span'),c=document.createElement('div');t.className='tier';n.className='place';c.className='chips';
t.appendChild(n);t.appendChild(c);list.querySelector('.tiers').insertBefore(t,tiers[to.insert]||null);c.appendChild(chip);}
if(!chipsOf(from).length){from.remove();}renumberTiers(list);}
function useful(list,chip,to){var tiers=tiersOf(list),i=tiers.indexOf(chip.closest('.tier')),alone=chipsOf(tiers[i]).length===1;
return to.join!==undefined?to.join!==i:!(alone&&(to.insert===i||to.insert===i+1));}
function targetAt(list,y){var tiers=tiersOf(list);
for(var i=0;i<tiers.length;i++){var r=tiers[i].getBoundingClientRect();if(y<r.top){return {insert:i};}
if(y<=r.bottom){var f=(y-r.top)/r.height;return f<.28?{insert:i}:f>.72?{insert:i+1}:{join:i};}}
return {insert:tiers.length};}
function showTarget(list,to){var box=list.querySelector('.tiers'),line=box.querySelector('.drop-line'),tiers=tiersOf(list);
tiers.forEach(function(t,i){t.classList.toggle('join-target',!!to&&to.join===i);});
if(!to||to.insert===undefined){if(line){line.remove();}return;}
if(!line){line=document.createElement('div');line.className='drop-line';box.appendChild(line);}
var k=to.insert;line.style.top=(k<tiers.length?tiers[k].offsetTop-3:tiers[k-1].offsetTop+tiers[k-1].offsetHeight+3)+'px';}
function dragMove(e){var d=drag;
if(!d.lifted){if(Math.abs(e.clientX-d.x)+Math.abs(e.clientY-d.y)<5){return;}d.lifted=true;d.chip.classList.add('lifted');document.body.classList.add('sorting');}
d.chip.style.transform='translate('+(e.clientX-d.x)+'px,'+(e.clientY-d.y)+'px)';
var to=targetAt(d.list,e.clientY);d.to=useful(d.list,d.chip,to)?to:null;showTarget(d.list,d.to);}
function dragEnd(cancel){var d=drag;drag=null;try{d.list.releasePointerCapture(d.id);}catch(x){}document.body.classList.remove('sorting');
showTarget(d.list,null);d.chip.classList.remove('lifted');d.chip.style.transform='';
if(!cancel&&d.lifted&&d.to){moveChip(d.list,d.chip,d.to);d.chip.focus({preventScroll:true});saveList(d.list);}}
function wireList(list){list.querySelector('.hint').hidden=false;
list.querySelectorAll('.chip').forEach(function(chip){if(wired.has(chip)){return;}wired.set(chip,true);
chip.addEventListener('pointerdown',function(e){if(drag||!e.isPrimary||e.button!==0){return;}e.preventDefault();var l=chip.closest('.olist');
drag={list:l,chip:chip,id:e.pointerId,x:e.clientX,y:e.clientY,lifted:false,to:null};chip.focus({preventScroll:true});try{l.setPointerCapture(e.pointerId);}catch(x){}});
chip.addEventListener('keydown',function(e){var step={ArrowUp:-1,ArrowDown:1}[e.key];if(!step||drag){return;}e.preventDefault();
var l=chip.closest('.olist'),tiers=tiersOf(l),i=tiers.indexOf(chip.closest('.tier')),to;
if(chipsOf(tiers[i]).length>1){to={insert:step<0?i:i+1};}else if(tiers[i+step]){to={join:i+step};}else{return;}
moveChip(l,chip,to);chip.focus();saveList(l);});});}
var tip=document.createElement('div');tip.className='bartip';tip.hidden=true;tip.setAttribute('role','tooltip');document.body.appendChild(tip);
function barText(t,x){var w=Number(t.dataset.w),te=t.dataset.t===undefined?null:Number(t.dataset.t),win=t.dataset.label==='Weekly'?'the week':'the 5-hour window';
if(!(w>=0)){return '';}var slider=t.querySelector('input.limit-slider:not(.off)'),lim=slider?Number(slider.value):(t.dataset.limit===undefined?null:Number(t.dataset.limit)),r=t.querySelector('.reserve'),held=r?parseFloat(r.style.width)||0:0;
if(lim!==null&&Math.abs(x-lim)<=2){return '<b>Limit</b>: this account is switched off below '+lim+'% left and back on after '+win.replace('the ','its ')+' resets.';}
if(te!==null&&Math.abs(x-te)<=2){return '<b>Even pace</b>: steady use would leave '+te+'% of '+win+' now. '+(w===te?'You are right on it.':w>te?'You have '+(w-te)+' points to spare.':'You have used '+(te-w)+' points more.');}
if(x<held){return '<b>Held back</b>: '+held+'% of '+win+' is below your limit, where this account is switched off, so it cannot be used.';}
if(x<w){return '<b>'+(w-held)+'% left</b> of '+win+(held?' before the limit.':'.');}
return '<b>'+(100-w)+'% used</b> of '+win+'.';}
function showTip(e){var t=e.target.closest&&e.target.closest('.track');if(!t||drag||(e.pointerType!=='touch'&&e.buttons)){tip.hidden=true;return;}
var r=t.getBoundingClientRect(),x=Math.max(0,Math.min(100,(e.clientX-r.left)/r.width*100)),html=barText(t,x);if(!html){tip.hidden=true;return;}
tip.innerHTML=html;tip.hidden=false;var half=tip.offsetWidth/2;tip.style.left=Math.max(half+4,Math.min(innerWidth-half-4,e.clientX))+'px';tip.style.top=r.top+'px';}
var tipTimer=null;
document.addEventListener('pointermove',function(e){if(e.pointerType!=='touch'){showTip(e);}});
document.addEventListener('pointerdown',function(e){if(e.pointerType==='touch'){showTip(e);clearTimeout(tipTimer);tipTimer=setTimeout(function(){tip.hidden=true;},2500);}});
document.addEventListener('scroll',function(){tip.hidden=true;},true);
document.addEventListener('keydown',function(e){if(e.key==='Escape'&&drag){dragEnd(true);}});
document.addEventListener('click',function(e){document.querySelectorAll('details.sites[open]').forEach(function(d){if(!d.contains(e.target)){d.open=false;}});});
document.addEventListener('keydown',function(e){if(e.key!=='Escape'){return;}document.querySelectorAll('details.sites[open]').forEach(function(d){d.open=false;d.querySelector('summary').focus();});});
document.addEventListener('pointermove',function(e){if(drag&&e.pointerId===drag.id){dragMove(e);}});
document.addEventListener('pointerup',function(e){if(drag&&e.pointerId===drag.id){dragEnd(false);}});
document.addEventListener('pointercancel',function(e){if(drag&&e.pointerId===drag.id){dragEnd(true);}});
var NAME=/^[a-z0-9][a-z0-9-]{0,39}$/;
function wireRename(card){var btn=card.querySelector('.rename-btn'),f=card.querySelector('form.rename');if(!btn||!f){return;}
btn.hidden=false;if(wired.has(f)){return;}wired.set(f,true);
var input=f.querySelector('input'),name=card.querySelector('.name'),why=document.createElement('span');why.className='why';
function close(){f.hidden=true;name.hidden=false;btn.hidden=false;why.remove();input.value=f.dataset.old;input.removeAttribute('aria-invalid');}
function problem(){var v=input.value.trim(),taken=Array.from(document.querySelectorAll('section.acct')).map(function(c){return c.dataset.key;});
if(!NAME.test(v)){return 'Use lowercase letters, digits and dashes.';}if(v!==f.dataset.old&&taken.indexOf(v)>=0){return 'That name is already used.';}return '';}
btn.addEventListener('click',function(){name.hidden=true;btn.hidden=true;f.hidden=false;input.focus();input.select();});
f.querySelector('.cancel').addEventListener('click',close);
input.addEventListener('keydown',function(e){if(e.key==='Escape'){e.preventDefault();close();}});
input.addEventListener('input',function(){var p=problem();input.setAttribute('aria-invalid',String(!!p));if(p){why.textContent=p;f.appendChild(why);}else{why.remove();}});
f.addEventListener('submit',function(e){e.preventDefault();var v=input.value.trim(),p=problem();if(p){why.textContent=p;f.appendChild(why);return;}
if(v===f.dataset.old){close();return;}f.hidden=true;name.hidden=false;save({rename_account:f.dataset.old+'>'+v});});}
function wireBanked(b){b.disabled=b.dataset.usable!=='true';if(wired.has(b)){return;}wired.set(b,true);
b.addEventListener('click',function(){if(b.dataset.usable!=='true'){return;}
if(!window.confirm('Use one banked reset of '+b.dataset.account+' now? It clears the account\'s usage limits and cannot be undone.')){return;}
b.disabled=true;save({banked_reset_request:b.dataset.account+'>'+Date.now()});});}
function wireEnable(b){b.disabled=false;if(wired.has(b)){return;}wired.set(b,true);
b.addEventListener('click',function(){b.disabled=true;save({enable_account_request:b.dataset.account+'>'+Date.now()});});}
function wireSwitch(cb){cb.disabled=false;if(wired.has(cb)){return;}wired.set(cb,true);
cb.addEventListener('change',function(){var on=cb.checked,a=cb.dataset.account;cb.checked=!on;
if(!on){var prov=cb.closest('[data-key^="provider-"]'),others=prov?Array.from(prov.querySelectorAll('input.acct-on:checked')).filter(function(o){return o!==cb;}):[];
if(!others.length&&!window.confirm('Turn off '+a+'? It is the last account on for this provider, so its requests will fail until you switch one on.')){return;}}
cb.disabled=true;var v={};v[on?'enable_account_request':'disable_account_request']=a+'>'+Date.now();save(v);});}
function wireEditors(){
document.querySelectorAll('section.acct').forEach(wireRename);
document.querySelectorAll('input.acct-on').forEach(wireSwitch);
document.querySelectorAll('button.enable-btn').forEach(wireEnable);
document.querySelectorAll('form.only').forEach(function(f){var sel=f.querySelector('select'),t=f.querySelector('input.only-time'),b=f.querySelector('button');
sel.disabled=false;t.disabled=false;b.disabled=false;if(wired.has(f)){return;}wired.set(f,true);
function sync(){t.hidden=sel.value!=='time';}sel.addEventListener('change',sync);sync();
f.addEventListener('submit',function(e){e.preventDefault();var u='';if(sel.value==='used-up'){u='used-up';}
else if(sel.value==='time'){if(!/^\d\d:\d\d$/.test(t.value)){say('Pick the time to use only this account until.',true);return;}
var p=t.value.split(':'),d=new Date();d.setHours(Number(p[0]),Number(p[1]),0,0);if(d<=new Date()){d.setDate(d.getDate()+1);}u=d.toISOString();}
var v={};v[f.dataset.field]=f.dataset.account;v[f.dataset.untilField]=u;f.closest('details').open=false;save(v);});});
document.querySelectorAll('button.only-stop').forEach(function(b){b.disabled=false;if(wired.has(b)){return;}wired.set(b,true);
b.addEventListener('click',function(){var v={};v[b.dataset.field]='';v[b.dataset.untilField]='';save(v);});});
document.querySelectorAll('button.banked-use').forEach(wireBanked);
document.querySelectorAll('.olist').forEach(wireList);
document.querySelectorAll('button.order-mode').forEach(function(b){b.disabled=false;if(wired.has(b)){return;}wired.set(b,true);
b.addEventListener('click',function(){if(b.getAttribute('aria-pressed')==='true'){return;}var v={};v[b.dataset.modeField]=b.dataset.mode;
save(v,function(){b.parentNode.querySelectorAll('button.order-mode').forEach(function(o){o.setAttribute('aria-pressed',String(o===b));});});});});
document.querySelectorAll('input.start-time').forEach(function(i){i.disabled=false;if(wired.has(i)){return;}wired.set(i,true);
function keep(){if(!i.value){i.value=i.dataset.saved;say('Pick the time to start a window.',true);return;}if(i.value===i.dataset.saved){return;}
var v={start_windows_time:i.value};save(v,function(){i.dataset.saved=v.start_windows_time;});}
i.addEventListener('blur',keep);i.addEventListener('keydown',function(e){if(e.key==='Enter'){i.blur();}});});
document.querySelectorAll('button.order-reset').forEach(function(b){b.disabled=false;if(wired.has(b)){return;}wired.set(b,true);
b.addEventListener('click',function(){var v={};b.dataset.orderFields.split(',').forEach(function(f){v[f]='';});save(v);});});
document.querySelectorAll('button[data-field]').forEach(function(b){b.disabled=false;if(wired.has(b)){return;}wired.set(b,true);b.addEventListener('click',function(){
var on=b.getAttribute('aria-pressed')!=='true',v={};v[b.dataset.field]=on;
save(v,function(){b.setAttribute('aria-pressed',String(on));b.textContent=on?'On':'Off';b.closest('.rule').className='rule '+(on?'on':'off');});});});
document.querySelectorAll('form.setting').forEach(function(f){var nums=Array.from(f.querySelectorAll('input[type=number]')),btn=f.querySelector('button[type=submit]'),reset=f.querySelector('button.reset');
nums.forEach(function(n){n.disabled=false;});btn.disabled=false;reset.disabled=false;if(wired.has(f)){wired.get(f)();return;}
function valid(n){var v=Number(n.value);return n.value!==''&&Number.isInteger(v)&&v>=Number(n.min)&&v<=Number(n.max);}
function sync(){var dirty=nums.some(function(n){return n.value!==n.dataset.saved;});f.dataset.dirty=String(dirty);btn.hidden=!dirty;
btn.disabled=!nums.every(valid);nums.forEach(function(n){n.setAttribute('aria-invalid',String(!valid(n)));});
reset.hidden=nums.every(function(n){return n.value===n.dataset.default&&n.dataset.saved===n.dataset.default;});
reset.title='Defaults: '+nums.map(function(n){return n.dataset.default+' '+n.parentNode.textContent.trim();}).join(', ');}
function submit(){if(!nums.every(valid)){return;}var v={};nums.forEach(function(n){v[n.dataset.field]=Number(n.value);});
save(v,function(){nums.forEach(function(n){n.dataset.saved=n.value;});sync();});}
wired.set(f,sync);nums.forEach(function(n){n.addEventListener('input',sync);});sync();
f.addEventListener('submit',function(e){e.preventDefault();submit();});
reset.addEventListener('click',function(){nums.forEach(function(n){n.value=n.dataset.default;});sync();submit();});});
document.querySelectorAll('form.limit').forEach(function(f){var meter=f.closest('.meter'),cb=f.querySelector('input.limit-on'),pc=f.querySelector('input.pace-on'),uc=f.querySelector('input.until-on'),ut=f.querySelector('input.until-time'),pp=f.querySelector('input.pace-pts'),num=f.querySelector('input.limit-pct'),btn=f.querySelector('button');
var ranges=meter.querySelectorAll('input[type=range]'),marks=meter.querySelectorAll('.mark'),reserve=meter.querySelector('.reserve'),track=meter.querySelector('.track'),heldText=meter.querySelector('.held');
cb.disabled=false;num.disabled=false;btn.disabled=false;if(pc){pc.disabled=false;}if(pp){pp.disabled=false;}if(uc){uc.disabled=false;ut.disabled=false;}
if(wired.has(f)){wired.get(f)();return;}
function hm(iso){var d=new Date(iso);return isNaN(d)?'':('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2);}
function nextAt(t){var p=t.split(':'),d=new Date();d.setHours(Number(p[0]),Number(p[1]),0,0);if(d<=new Date()){d.setDate(d.getDate()+1);}return d.toISOString();}
function untilDirty(){if(!uc){return false;}var s=f.dataset.savedUntil;return uc.checked!==(s!=='')||(uc.checked&&ut.value!==hm(s));}
if(uc&&f.dataset.savedUntil){ut.value=hm(f.dataset.savedUntil);}
function sync(){var n=Number(num.value),valid=num.value!==''&&Number.isInteger(n)&&n>=0&&n<=100;
var dirty=String(cb.checked)!==f.dataset.savedOn||num.value!==f.dataset.savedValue||(pc&&String(pc.checked)!==f.dataset.savedPace)||(pp&&pp.value!==f.dataset.savedPacePct)||untilDirty();f.dataset.dirty=String(dirty);btn.hidden=!dirty;
var at=cb.checked?n:0;
ranges.forEach(function(r){r.classList.toggle('off',!cb.checked);r.disabled=false;r.setAttribute('aria-valuetext',cb.checked?n+'% left, window limit':'No limit');if(valid||!cb.checked){r.value=at;}});
marks.forEach(function(m){m.classList.toggle('off',!cb.checked);if(valid||!cb.checked){m.style.left=at+'%';}});
if(reserve&&(valid||!cb.checked)){var w=Number(track.dataset.w),held=at;
if(pc&&pc.checked&&!(uc&&uc.checked)&&track.dataset.t!==undefined){held=Math.max(held,Number(track.dataset.t)-Number(pp?pp.value:0));}
held=Math.max(0,Math.min(w,held));reserve.style.width=held+'%';
if(heldText){heldText.hidden=!held;heldText.querySelector('.held-n').textContent=held;meter.querySelector('.usable').textContent=w-held;}}
f.querySelector('.limit-state').textContent=cb.checked?'Stop below':'Off · stop below';
if(pc){f.querySelector('.pace-state').textContent=pc.checked?'Keep to pace':'Off · keep to pace';}
if(uc){if(uc.checked&&!ut.value){ut.value='07:00';}ut.hidden=!uc.checked;f.querySelector('.until-state').textContent=uc.checked?'Spend freely until':'Off · spend freely until a time';
f.querySelector('.until-note').hidden=!uc.checked;}}
cb.addEventListener('change',sync);num.addEventListener('input',sync);if(pc){pc.addEventListener('change',sync);}if(pp){pp.addEventListener('input',sync);}if(uc){uc.addEventListener('change',sync);ut.addEventListener('input',sync);}
ranges.forEach(function(r){r.addEventListener('input',function(){cb.checked=Number(r.value)>0;num.value=cb.checked?r.value:f.dataset.savedValue;sync();});});
f.addEventListener('submit',function(e){e.preventDefault();var n=Number(num.value);
if(num.value===''||!Number.isInteger(n)||n<0||n>100){say('A limit is a whole number from 0 to 100.',true);return;}
var on=cb.checked,v={};v[f.dataset.switch]=on;v[f.dataset.pct]=n;if(pc){v[f.dataset.pace]=pc.checked;}
if(pp){var q=Number(pp.value);if(pp.value===''||!Number.isInteger(q)||q<0||q>100){say('Pace points are a whole number from 0 to 100.',true);return;}v[f.dataset.pacePct]=q;}
if(uc){if(uc.checked&&!/^\d\d:\d\d$/.test(ut.value)){say('Pick the time to spend freely until.',true);return;}v[f.dataset.until]=uc.checked?nextAt(ut.value):'';}
save(v,function(){f.dataset.savedOn=String(on);f.dataset.savedValue=String(n);if(pc){f.dataset.savedPace=String(pc.checked);}if(pp){f.dataset.savedPacePct=pp.value;}if(uc){f.dataset.savedUntil=v[f.dataset.until];}sync();});});wired.set(f,sync);sync();});
}
localize(document);wireEditors();schedule();setInterval(function(){localize(document);},20000);
})();`

// The script shows every <time data-f> in the viewer's time zone (localize);
// the server's text, in its detected zone, stays when Intl is missing.

// The Management Center floats its own toolbar (about 180 x 52 px) over the
// top right of plugin pages; the header keeps clear of it (padding-right,
// margin-bottom), so nothing of ours sits underneath.
// pageCSP allows exactly pageScript, same-origin fetches and inline styles.
var pageCSP = func() string {
	sum := sha256.Sum256([]byte(pageScript))
	return "default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-" +
		base64.StdEncoding.EncodeToString(sum[:]) + "'; connect-src 'self'; form-action 'none'; base-uri 'none'"
}()

var page = template.Must(template.New("page").Funcs(template.FuncMap{
	"width": width, "dict": dict, "join": join, "floor": floor, "sub": sub, "reserve": reserve, "inc": inc, "siteCount": siteCount,
	"paceTolerance": func() int { return paceTolerance },
	// clock takes the HH:MM from "Mon 07:00" for a time input's first value.
	"clock": func(s string) string {
		if i := strings.LastIndex(s, " "); i >= 0 {
			return s[i+1:]
		}
		return s
	},
}).Parse(`<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Usage routing</title>
<style>
:root{color-scheme:light;
 --ink:#0b0b0b;--ink2:#52514e;--muted:#6f6d68;--line:rgba(11,11,11,.10);--card:#fcfcfb;--track:#e1e0d9;
 --control:#fff;--control-border:#c8c7c2;--pop:#fcfcfb;
 --fill:#2a78d6;--accent:#2a78d6;--accent-wash:rgba(42,120,214,.08);
 --good:#0ca30c;--warning:#fab219;--serious:#ec835a;--critical:#d03b3b;--neutral:#898781}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){color-scheme:dark;
 --ink:#f0efec;--ink2:#c3c2b7;--muted:#aaa89f;--line:rgba(255,255,255,.10);--card:rgba(255,255,255,.03);--track:#2c2c2a;
 --control:#242421;--control-border:#55554e;--pop:#1d1d1b;
 --fill:#3987e5;--accent:#3987e5;--accent-wash:rgba(57,135,229,.10)}}
:root[data-theme=dark]{color-scheme:dark;
 --ink:#f0efec;--ink2:#c3c2b7;--muted:#aaa89f;--line:rgba(255,255,255,.10);--card:rgba(255,255,255,.03);--track:#2c2c2a;
 --control:#242421;--control-border:#55554e;--pop:#1d1d1b;
 --fill:#3987e5;--accent:#3987e5;--accent-wash:rgba(57,135,229,.10)}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;color:var(--ink);margin:0;padding:20px 24px 32px;background:transparent}
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 14px;margin-bottom:28px;padding-right:200px}
h1{font-size:20px;font-weight:650;margin:0}
.sub{color:var(--muted);font-size:13px}
.warn{color:var(--ink);border:1px solid var(--line);border-left:3px solid var(--critical);background:var(--card);border-radius:8px;padding:8px 12px;margin:0 0 12px}
h2{font-size:12px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:26px 0 10px}
.rules{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px}
.rule{border:1px solid var(--line);background:var(--card);border-radius:10px;padding:10px 12px}
.rule .top{display:flex;align-items:center;justify-content:space-between;gap:8px;font-weight:600}
.state{font-size:12px;font-weight:600;padding:1px 8px;border-radius:999px;border:1px solid var(--line);color:var(--ink2);white-space:nowrap}
.rule.on .state{color:var(--ink);background:var(--accent-wash);border-color:var(--accent)}
.rule.off{opacity:.62}
.rule p{margin:4px 0 0;color:var(--muted);font-size:12.5px}
form.setting{display:flex;flex-wrap:wrap;align-items:center;gap:6px 4px;margin:6px 0 0;color:var(--muted);font-size:12.5px}
form.setting .num{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
form.setting input{width:52px;font:inherit;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:2px 6px}
form.setting input[aria-invalid=true]{border-color:var(--critical)}
form.setting button{font:inherit;font-size:12px;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:3px 10px;cursor:pointer;margin:0}
form.setting :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
form.setting .actions{display:flex;align-items:center;gap:8px;flex-basis:100%;margin-top:4px}
form.setting .actions:not(:has(button:not([hidden]))){display:none}
form.setting button.reset{display:inline-flex;align-items:center;gap:5px;margin:0;color:var(--ink2)}
form.setting button.reset svg{width:12px;height:12px}
form.setting button:hover{border-color:var(--accent)}
.start{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin:8px 0 6px}
.start-at{display:inline-flex;align-items:center;gap:6px;color:var(--muted);font-size:12.5px}
.start-time{font:inherit;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:2px 6px}
.start-time:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.rule p.problem{color:var(--critical)}
.rule form.setting+p,.rule .site-list p{margin-top:6px;font-size:12px}
.rule details.sites{position:relative;margin:8px 0 0;padding-top:6px;border-top:1px solid var(--line)}
.rule details.sites summary{display:flex;align-items:center;gap:5px;list-style:none;font-size:12px;font-weight:600;color:var(--ink2);border-radius:4px;user-select:none}
.rule details.sites summary::-webkit-details-marker{display:none}
.rule details.sites summary .chev{width:12px;height:12px;flex:none;color:var(--muted);transition:transform .15s}
.rule details.sites[open] summary .chev{transform:rotate(90deg)}
.rule details.sites summary .count{font-size:11px;font-weight:600;color:var(--ink2);background:var(--control);border:1px solid var(--control-border);border-radius:999px;padding:0 6px;font-variant-numeric:tabular-nums}
.rule details.sites summary:hover .chev{color:var(--ink)}
.rule details.sites summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.site-list{position:absolute;z-index:20;left:-13px;right:-13px;top:calc(100% + 6px);display:grid;gap:6px;padding:8px;background:var(--pop);border:1px solid var(--control-border);border-radius:10px;box-shadow:0 10px 28px rgba(0,0,0,.35)}
.site-list p{margin:2px 2px 0}
.site-group{border:1px solid var(--line);border-radius:8px;padding:6px 8px;display:flex;flex-wrap:wrap;align-items:center;gap:4px 6px;font-size:12px}
.site-group .who{flex-basis:100%;font-weight:600;color:var(--ink2)}
.site-group a{color:var(--ink);text-decoration:none;background:var(--control);border:1px solid var(--control-border);border-radius:999px;padding:1px 8px}
.site-group a:hover{border-color:var(--accent)}
.site-group.off{opacity:.6}
.watch{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card);padding:8px 12px;margin:0 0 12px;font-size:13px;color:var(--ink2)}
.watch .left{font-weight:600;color:var(--ink)}
.watch .bell{width:16px;height:16px;flex:none;color:var(--muted)}
.watch.announced{border-color:var(--accent);background:var(--accent-wash)}.watch.announced .bell{color:var(--accent)}.watch.announced .wh{color:var(--ink);font-weight:600}
.watch.down{border-left:3px solid var(--critical)}.watch.degraded{border-left:3px solid var(--warning)}
.watch .wtext{flex:1 1 300px;min-width:0}
.watch a{color:inherit;text-decoration:underline;text-decoration-color:var(--line);text-underline-offset:2px}.watch a:hover{text-decoration-color:currentColor}
.watch .wd{color:var(--muted)}.watch .wb{display:block;color:var(--muted);margin-top:2px}
.wsrc{display:flex;gap:4px 12px;flex-wrap:wrap;color:var(--muted);font-size:12px}
.src i{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:5px;background:var(--neutral);vertical-align:1px}
.src.ok i{background:var(--good)}.src.failing i{background:var(--warning)}.src.down i{background:var(--critical)}
.prov{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin:26px 0 10px}
.prov h2{margin:0;font-size:16px;letter-spacing:0;text-transform:capitalize;color:var(--ink)}
.prov .sub b{color:var(--ink);font-weight:600}
[data-key="provider-claude"]{--fill:#d97757}
.accts{position:relative;display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,320px),1fr));gap:12px}
.acct{border:1px solid var(--line);background:var(--card);border-radius:12px;padding:14px 16px}
.acct.pref{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent);background:var(--accent-wash)}
.acct.disabled>:not(.access):not(.head),.acct.disabled .head .name{opacity:.6}
.acct-switch{margin-left:auto;display:inline-flex;align-items:center;gap:7px;font-size:12px;color:var(--muted);cursor:pointer;flex-shrink:0}
.acct-switch input{appearance:none;-webkit-appearance:none;position:relative;width:30px;height:18px;border:1px solid var(--line);border-radius:999px;background:var(--track);margin:0;cursor:pointer}
.acct-switch input:before{content:"";position:absolute;width:12px;height:12px;left:2px;top:2px;border-radius:50%;background:var(--muted);transition:transform .12s}
.acct-switch input:checked{background:var(--accent);border-color:var(--accent)}
.acct-switch input:checked:before{transform:translateX(12px);background:#fff}
.acct-switch input:disabled{cursor:default;opacity:.55}
.acct-switch input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.acct-switch.on{color:var(--ink2)}
.head{display:flex;align-items:center;gap:10px;margin-bottom:12px}
.name{font-weight:650;font-size:15px}
.head .rank{margin-left:auto}
.head form.rename:not([hidden])~.acct-switch{display:none}
.rename-btn{display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;margin:-2px 0 -2px -4px;padding:0;border:0;border-radius:5px;background:none;color:var(--muted);cursor:pointer;opacity:.55}
.acct:hover .rename-btn,.rename-btn:focus-visible{opacity:1}
.rename-btn:hover{color:var(--ink);background:var(--accent-wash)}
.rename-btn svg{width:14px;height:14px}
.rename-btn:focus-visible,form.rename :focus-visible{outline:2px solid var(--accent);outline-offset:1px}
form.rename{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
form.rename input{width:150px;font:inherit;font-weight:650;font-size:14px;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:2px 7px}
form.rename input[aria-invalid=true]{border-color:var(--critical)}
form.rename button{font:inherit;font-size:12px;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:3px 10px;cursor:pointer}
form.rename button:hover{border-color:var(--accent)}
form.rename .why{flex-basis:100%;font-size:12px;color:var(--critical)}
.rank{color:var(--muted);font-size:12px;white-space:nowrap}
.rank b{font-size:14px;font-weight:650;color:var(--ink2);font-variant-numeric:tabular-nums}
.meter{margin:16px 0 0}
.meter .row{display:flex;justify-content:space-between;align-items:baseline;font-size:12.5px;color:var(--ink2)}
.balance{display:inline-flex;align-items:center;gap:9px}
.meter .val{font-size:22px;line-height:1.2;font-weight:650;letter-spacing:-.04em;color:var(--ink);font-variant-numeric:tabular-nums}
.meter .val small{font-size:12px;font-weight:400;letter-spacing:0;color:var(--muted)}
.pace{display:inline-flex;align-items:center;justify-content:center;width:22px;height:24px;color:var(--muted);border-radius:4px;cursor:help}
.pace svg{width:17px;height:17px}
.pace.exhausted{color:var(--critical)}
.pace:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.track{position:relative;height:10px;border-radius:3px;background:var(--track);margin:12px 0}
.fills{position:absolute;inset:0;border-radius:inherit;overflow:hidden}
.bar{height:100%;border-radius:3px;background:var(--fill)}
.reserve{position:absolute;left:0;top:0;bottom:0;background:color-mix(in srgb,var(--track) 62%,transparent)}
.even{position:absolute;z-index:1;top:-4px;bottom:-4px;width:2px;background:var(--ink);box-shadow:0 0 0 1px var(--pop);transform:translateX(-1px);pointer-events:none}
.bartip{position:fixed;z-index:30;max-width:260px;padding:6px 9px;border-radius:6px;background:#1d1d1b;color:#f0efec;font-size:12px;line-height:1.4;box-shadow:0 4px 14px rgba(0,0,0,.3);pointer-events:none;transform:translate(-50%,calc(-100% - 8px))}
.bartip b{font-weight:650}
@media(prefers-reduced-motion:no-preference){.bar{transition:width .3s ease}}
.mark{position:absolute;z-index:2;top:-5px;bottom:-5px;width:2px;background:var(--critical);transform:translateX(-1px);pointer-events:none}
.meter .val{white-space:nowrap}
@media(max-width:380px){.meter .val{text-align:right}.meter .held{display:block;line-height:1.3}.meter .held .dot{display:none}}
.mark.off{opacity:0}
.track:hover .mark.off,.track:has(.limit-slider:focus-visible) .mark.off{opacity:.6}
@media(hover:none){.mark.off{opacity:.6}}
.limit-slider.off{clip-path:inset(0 calc(100% - 24px) 0 0)}
.limit-slider.off:focus-visible{clip-path:none}
.limit-slider{position:absolute;z-index:3;left:-7px;top:-10px;width:calc(100% + 14px);height:28px;margin:0;padding:0;appearance:none;-webkit-appearance:none;background:transparent;cursor:ew-resize;touch-action:pan-y;border:0;border-radius:6px}
.limit-slider::-webkit-slider-runnable-track{height:8px;background:transparent}
.limit-slider::-webkit-slider-thumb{appearance:none;-webkit-appearance:none;width:14px;height:28px;margin-top:-10px;background:transparent;border:0}
.limit-slider::-moz-range-track{height:8px;background:transparent}
.limit-slider::-moz-range-thumb{width:14px;height:28px;background:transparent;border:0}
.limit-slider:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.routing-settings{border-top:1px solid var(--line);padding-top:16px}
.routing-settings summary{font-weight:600;color:var(--ink2)}
.routing-settings .rules{margin-top:12px}
.settings-hint{font-weight:400;color:var(--muted);margin-left:8px;font-size:12px}
.meter .when{font-size:12px;color:var(--muted)}
.banked{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px;margin-top:12px;padding:7px 10px;border:1px solid var(--line);border-radius:8px;font-size:12.5px;color:var(--ink2)}
.banked .bcount{flex:1 1 0;min-width:0;font-weight:600;color:var(--ink)}
.banked .bexp{white-space:nowrap;font-weight:400;color:var(--ink2)}
.banked .bwhy{color:var(--muted);flex-basis:100%}
.banked .bresult{flex-basis:100%;color:var(--muted)}.banked .bresult.spent{color:var(--good)}
.banked-use{margin-left:auto;font:inherit;font-size:12px;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:2px 12px;cursor:pointer}
.banked-use:hover:not(:disabled){border-color:var(--accent)}.banked-use:disabled{cursor:default;opacity:.5}
.banked-use:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.access{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin-top:12px;padding:9px 11px;border:1px solid var(--line);border-left:3px solid var(--serious);border-radius:8px;font-size:12.5px;color:var(--ink2)}
.access.off{border-left-color:var(--neutral)}
.access b{color:var(--ink);font-weight:600}
.access .atext{flex:1 1 220px}
.access .ahint{display:block;color:var(--muted);margin-top:2px}
.access .aresult{display:block;color:var(--critical);margin-top:4px}
.access .aact{display:flex;flex-wrap:wrap;gap:8px}
.abtn{font:inherit;font-size:12px;line-height:18px;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:3px 12px;cursor:pointer;text-decoration:none;white-space:nowrap}
.abtn.primary{color:#fff;background:var(--accent);border-color:var(--accent);font-weight:600}
.abtn:hover:not(:disabled){border-color:var(--accent)}.abtn:disabled{cursor:default;opacity:.5}
.abtn:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.foot{display:flex;flex-wrap:wrap;gap:4px 14px;margin-top:12px;padding-top:10px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
.foot b{color:var(--ink2);font-weight:600;font-variant-numeric:tabular-nums}
.why{color:var(--ink2)}
details{margin-top:28px}
summary{cursor:pointer;color:var(--muted);font-size:13px}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;margin-top:8px;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top;white-space:nowrap}
th{font-size:12px;color:var(--muted);font-weight:600}
td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
button,input{font:inherit;color:inherit}
button.state{cursor:pointer;background:transparent}
button.state:disabled{cursor:default}
button.state:focus-visible,form.limit :focus-visible,.keyform :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
form.limit{display:flex;align-items:center;flex-wrap:wrap;gap:6px 8px;margin-top:8px;font-size:12px;color:var(--ink2)}
form.limit label{display:inline-flex;align-items:center;gap:6px;cursor:pointer;min-height:28px}
form.limit input[type=checkbox]{appearance:none;-webkit-appearance:none;position:relative;width:30px;height:18px;border:1px solid var(--line);border-radius:999px;background:var(--track);margin:0;cursor:pointer;flex-shrink:0}
form.limit input[type=checkbox]:before{content:"";position:absolute;width:12px;height:12px;left:2px;top:2px;border-radius:50%;background:var(--muted)}
form.limit input[type=checkbox]:checked{background:var(--accent);border-color:var(--accent)}
form.limit input[type=checkbox]:checked:before{transform:translateX(12px);background:#fff}
form.limit input[type=number],.keyform input{width:56px;padding:3px 6px;border:1px solid var(--control-border);border-radius:6px;background:var(--control);font-variant-numeric:tabular-nums}
.keyform input{width:260px}
form.limit button,.keyform button{padding:3px 12px;border-radius:6px;border:1px solid var(--accent);background:var(--accent);color:#fff;font-weight:600;cursor:pointer}
form.limit :disabled{cursor:default;opacity:.7}
form.limit .pace-limit{flex-basis:100%;display:flex;flex-wrap:wrap;align-items:center;gap:5px}
form.limit .pace-limit small{color:var(--muted)}
form.limit input[type=number].pace-pts{width:44px}
.only-banner{display:flex;align-items:center;justify-content:space-between;gap:8px 12px;flex-wrap:wrap;margin:0 0 12px;padding:8px 12px;border:1px solid var(--line);border-left:3px solid var(--accent);border-radius:8px;background:var(--card);font-size:13px;color:var(--ink2)}
.only-banner b{color:var(--ink)}
details.only-pick{margin-top:10px;font-size:12.5px;color:var(--ink2)}
details.only-pick summary{cursor:pointer;color:var(--muted);width:max-content}
details.only-pick summary:hover{color:var(--ink)}
form.only{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-top:6px}
form.only select,form.only input{font:inherit;color:var(--ink);background:var(--control);border:1px solid var(--control-border);border-radius:6px;padding:3px 6px}
form.only .abtn{margin-left:auto}
form.limit .until-limit{flex-basis:100%;display:flex;flex-wrap:wrap;align-items:center;gap:6px}
form.limit .until-limit small{color:var(--muted)}
form.limit input[type=time]{padding:2px 6px;border:1px solid var(--control-border);border-radius:6px;background:var(--control);color:var(--ink);font:inherit;font-variant-numeric:tabular-nums}
@media(max-width:480px){body{padding:16px}.head{align-items:flex-start;flex-wrap:wrap}.settings-hint{display:block;margin:4px 0 0 14px}}
.msg{border:1px solid var(--line);border-left:3px solid var(--accent);background:var(--card);border-radius:8px;padding:8px 12px;margin:0 0 12px}
.msg.bad{border-left-color:var(--critical)}
.keyform{display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;margin:0 0 12px}
.refresh-controls{display:flex;align-items:center;flex-wrap:wrap;gap:8px 12px;margin:0 0 18px;font-size:12px;color:var(--ink2)}
.refresh-controls label{display:inline-flex;align-items:center;gap:8px}
.refresh-controls select,.refresh-controls button{font:inherit;color:var(--ink);border:1px solid var(--control-border);border-radius:6px;background:var(--control);padding:5px 10px}
.select{position:relative;display:inline-flex}
.select select{appearance:none;-webkit-appearance:none;padding-right:30px;cursor:pointer}
.select:after{content:"";position:absolute;right:12px;top:50%;width:6px;height:6px;border-right:1.5px solid var(--ink2);border-bottom:1.5px solid var(--ink2);transform:translateY(-70%) rotate(45deg);pointer-events:none}
.refresh-controls option{color:var(--ink);background:var(--control)}
.order-note{display:inline-flex;align-items:center;gap:6px;margin-left:auto;align-self:center;font-size:12px;color:var(--muted)}
button.link{display:inline-flex;align-items:center;gap:5px;padding:3px 10px 3px 8px;font:inherit;font-size:12px;font-weight:600;line-height:18px;color:var(--accent);background:var(--accent-wash);border:1px solid transparent;border-radius:999px;cursor:pointer;transition:border-color .15s,background .15s}
button.link svg{width:12px;height:12px;flex:none;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
button.link:hover{border-color:var(--accent)}
button.link:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button.link:disabled{color:var(--muted);background:none;border-color:var(--line);cursor:default}
.seg{display:inline-flex;gap:2px;padding:2px;border:1px solid var(--control-border);border-radius:999px}
.seg button{padding:1px 9px;font:inherit;font-size:12px;font-weight:600;line-height:18px;color:var(--muted);background:none;border:0;border-radius:999px;cursor:pointer}
.seg button:hover{color:var(--ink)}
.seg button[aria-pressed=true]{color:var(--ink);background:var(--accent-wash);box-shadow:inset 0 0 0 1px var(--accent)}
.seg button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.seg button:disabled{cursor:default}
.seg{position:relative}
.seg .tip{position:absolute;z-index:20;right:0;top:calc(100% + 8px);width:320px;padding:10px 12px;font-size:12.5px;font-weight:400;line-height:1.5;color:var(--ink2);text-align:left;white-space:normal;background:var(--pop);border:1px solid var(--control-border);border-radius:10px;box-shadow:0 10px 28px rgba(0,0,0,.35);visibility:hidden;opacity:0;transition:opacity .12s,visibility 0s .12s;pointer-events:none}
.seg .tip b{color:var(--ink)}
.seg .tip .eg{display:block;margin-top:6px}
.seg button:hover+.tip,.seg button:focus-visible+.tip{visibility:visible;opacity:1;transition-delay:.2s,.2s}
.history{display:inline-flex;gap:6px}
.history button{display:inline-flex;align-items:center;gap:5px}
.history button:disabled{color:var(--muted);cursor:default;opacity:.6}
.history svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.grip{display:inline-grid;grid-template-columns:repeat(2,3px);gap:3px;padding:4px 3px;margin:-4px 6px -4px -6px;border-radius:4px;cursor:grab;vertical-align:middle}
.grip i{width:3px;height:3px;border-radius:50%;background:var(--muted)}
.grip:hover i{background:var(--ink2)}
.grip:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
body.sorting,body.sorting *{cursor:grabbing!important;user-select:none}
.orders{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:12px;margin:0 0 12px}
.olist{border:1px solid var(--line);background:var(--card);border-radius:12px;padding:10px 14px 12px}
.otitle{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:13px;font-weight:600;color:var(--ink2);margin-bottom:8px}
.otitle .hint{font-weight:400;font-size:11.5px;color:var(--muted);text-align:right}
.tiers{position:relative;display:flex;flex-direction:column;gap:6px}
.tier{display:flex;align-items:center;gap:8px;border:1px dashed transparent;border-radius:9px;padding:3px}
.tier.shared{border-color:var(--control-border)}
.tier.join-target{border-color:var(--accent);background:var(--accent-wash)}
.place{width:14px;text-align:right;font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums;flex-shrink:0}
.chips{display:flex;flex-wrap:wrap;gap:6px;flex:1}
.chip{display:inline-flex;align-items:center;gap:6px;padding:4px 10px 4px 4px;border:1px solid var(--line);border-radius:8px;background:var(--control);font-size:13px;font-weight:600;cursor:grab;touch-action:none;user-select:none;-webkit-user-select:none}
.chip .grip{margin:0;padding:3px;cursor:inherit}
.chip small{font-weight:400;font-size:11.5px;color:var(--muted)}
.chip.chosen{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}
.chip:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.chip.lifted{position:relative;z-index:5;box-shadow:0 8px 22px rgba(0,0,0,.35)}
.drop-line{position:absolute;left:22px;right:0;height:2px;margin-top:-1px;background:var(--accent);border-radius:1px;pointer-events:none}
.refresh-controls button{cursor:pointer}
.refresh-controls :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
#refresh-note{color:var(--muted)}
</style></head><body>
{{define "pace"}}<span class="pace{{if eq .State "exhausted"}} exhausted{{end}}" tabindex="0" role="img" aria-label="{{or .Label "Pace unavailable"}}" title="{{or .Label "Pace unavailable"}}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{{if eq .State "exhausted"}}<circle cx="12" cy="12" r="9"/><path d="M12 7v6m0 4h.01"/>{{else if eq .State "ahead"}}<path d="m3 17 6-6 4 4 8-10M15 5h6v6"/>{{else if eq .State "under"}}<path d="m3 7 6 6 4-4 8 10M15 19h6v-6"/>{{else if eq .State "on"}}<path d="M4.9 19a9 9 0 1 1 14.2 0M12 13l4-5"/><circle cx="12" cy="13" r="1"/>{{else}}<path d="M7 12h10"/>{{end}}</svg></span>{{end}}
{{define "time"}}{{if .ISO}}<time datetime="{{.ISO}}" data-f="{{.F}}">{{.Text}}</time>{{else}}{{.Text}}{{end}}{{end}}
{{define "watchhead"}}{{.Label}}{{if .At}} {{template "time" (dict "ISO" .At "F" "moment" "Text" .AtText)}}{{end}}{{if .Text}}: “{{.Text}}”{{end}}{{end}}
{{define "access"}}{{$out := eq .Access "refresh-revoked"}}<div class="access{{if not .Access}} off{{end}}" data-key="access"><div class="atext"><b>{{if $out}}Signed out{{else if .Access}}No access{{else}}Turned off{{end}}</b><span class="ahint">{{if $out}}Its login expired or was revoked. Sign in again with this account on the OAuth page; if it stays off afterwards, press Enable.{{else if .Access}}Its subscription or account access ended. Once it is back, press Enable.{{else}}Not used until you switch it on (top right).{{end}}</span>{{with .Enable}}{{if not .OK}}<span class="aresult">{{.Result}}</span>{{end}}{{end}}</div><div class="aact">{{if $out}}<a class="abtn primary" href="/management.html#/oauth" target="_blank" rel="noopener">Sign in again</a>{{end}}{{if .Access}}<button type="button" class="abtn enable-btn{{if not $out}} primary{{end}}" data-account="{{.Account}}" disabled>Enable</button>{{end}}</div></div>{{end}}
{{define "meter"}}{{$held := reserve .W (floor .Limit .Pace)}}<div class="meter" data-key="{{.Label}}"><div class="row"><span>{{.Label}}</span><span class="balance"><span class="val">{{if ge .W 0}}<small class="held"{{if not $held}} hidden{{end}}><span class="held-n">{{$held}}</span>% held back<span class="dot"> · </span></small><span class="usable">{{sub .W $held}}</span>% <small>left</small>{{else}}<small>No data</small>{{end}}</span>{{template "pace" .Pace}}</span></div>
<div class="track" data-label="{{.Label}}" data-w="{{.W}}"{{if .Pace.TimeLeft}} data-t="{{width .Pace.TimeLeft}}"{{end}}{{if .Limit.Field}}{{if .Limit.On}} data-limit="{{.Limit.Value}}"{{end}}{{else if ge .L 0}} data-limit="{{.L}}"{{end}}><div class="fills"><div class="bar" role="meter" aria-label="{{.Label}} left" aria-valuemin="0" aria-valuemax="100"{{if ge .W 0}} aria-valuenow="{{.W}}"{{end}} style="width:{{if ge .W 0}}{{.W}}{{else}}0{{end}}%"></div>{{if .Limit.Field}}<div class="reserve" style="width:{{$held}}%"></div>{{end}}</div>{{if and .Pace.TimeLeft (ge .W 0)}}<div class="even" style="left:{{width .Pace.TimeLeft}}%" aria-hidden="true"></div>{{end}}{{if .Limit.Field}}<div class="mark{{if not .Limit.On}} off{{end}}" style="left:{{if .Limit.On}}{{.Limit.Value}}{{else}}0{{end}}%" aria-hidden="true"></div><input class="limit-slider{{if not .Limit.On}} off{{end}}" type="range" min="0" max="100" step="1" value="{{if .Limit.On}}{{.Limit.Value}}{{else}}0{{end}}" aria-label="{{.Label}} limit for {{.Account}}, percent left" disabled>{{else if ge .L 0}}<div class="mark" style="left:{{.L}}%" title="limit {{.L}}%" aria-hidden="true"></div>{{end}}</div>
<div class="when">{{if .At}}resets {{template "time" (dict "ISO" .ISO "F" "day" "Text" .At)}}{{if .In}} · {{.In}}{{end}}{{else}}reset time unknown{{end}}</div>
{{if .Limit.Field}}<form class="limit" data-switch="{{.Limit.Field}}" data-pct="{{.Limit.PctField}}" data-saved-on="{{.Limit.On}}" data-saved-value="{{.Limit.Value}}"{{if .Limit.PaceField}} data-pace="{{.Limit.PaceField}}" data-saved-pace="{{.Limit.Pace}}"{{end}}{{if .Limit.PacePctFld}} data-pace-pct="{{.Limit.PacePctFld}}" data-saved-pace-pct="{{.Limit.PacePct}}"{{end}}{{if .Limit.UntilField}} data-until="{{.Limit.UntilField}}" data-saved-until="{{.Limit.Until}}"{{end}}><label><input type="checkbox" class="limit-on"{{if .Limit.On}} checked{{end}} disabled role="switch" aria-label="Enable {{.Label}} limit for {{.Account}}"><span class="limit-state">{{if .Limit.On}}Stop below{{else}}Off · stop below{{end}}</span></label><input type="number" class="limit-pct" min="0" max="100" step="1" value="{{.Limit.Value}}" disabled aria-label="{{.Label}} limit for {{.Account}}, percent left"> % left{{if .Limit.PaceField}}<span class="pace-limit" title="Switches {{.Account}} off while it is more than this many points over an even pace in this window (more used than time gone by), and back on as soon as time catches up. Spend freely until uses the same points."><label><input type="checkbox" class="pace-on"{{if .Limit.Pace}} checked{{end}} disabled role="switch" aria-label="Keep {{.Account}} to pace in {{.Label}}"><span class="pace-state">{{if .Limit.Pace}}Keep to pace{{else}}Off · keep to pace{{end}}</span></label> <small>within</small>{{if .Limit.PacePctFld}}<input type="number" class="pace-pts" min="0" max="100" step="1" value="{{.Limit.PacePct}}" disabled aria-label="Points over even pace allowed for {{.Account}} in {{.Label}}">{{else}}<small>{{paceTolerance}}</small>{{end}}<small>pts</small></span>{{end}}{{if .Limit.UntilField}}<span class="until-limit" title="{{if .Limit.Full}}Lets {{.Account}} use as much as it likes until this time while keeping its 5-hour allowance at 100% then: the 5-hour floor and pace wait until that time and apply again after it, and no new 5-hour window starts in the last 5 hours before it.{{else}}Lets {{.Account}} use as much as it likes until this time, as long as it is within its pace points of an even pace in this window when the time comes. Afterwards Keep to pace applies as set.{{end}}"><label><input type="checkbox" class="until-on"{{if .Limit.Until}} checked{{end}} disabled role="switch" aria-label="Let {{.Account}} spend freely in {{.Label}} until a time"><span class="until-state">{{if .Limit.Until}}Spend freely until{{else}}Off · spend freely until a time{{end}}</span></label> <input type="time" class="until-time" step="60"{{if .Limit.Until}} value="{{.Limit.UntilText | clock}}"{{else}} hidden{{end}} disabled aria-label="Time to spend {{.Account}} freely until"> <small class="until-note"{{if not .Limit.Until}} hidden{{end}}>{{if .Limit.Full}}100% left then{{else}}then on pace{{end}}{{if .Limit.UntilText}} · {{.Limit.UntilText}}{{end}}</small></span>{{end}} <button type="submit" hidden disabled>Save</button></form>{{end}}
</div>{{end}}
<header><h1>Usage routing</h1><span id="updated" class="sub">{{with .Status}}Usage checked {{template "time" (dict "ISO" .UsageCheckedAt "F" "stamp" "Text" .Updated)}}{{if ne .SettingsSource "dashboard"}} ({{.SettingsSource}} in use){{end}}{{end}}</span></header>
<div class="refresh-controls"><label for="refresh-interval">Usage updates <span class="select"><select id="refresh-interval" data-seconds="{{with .Status}}{{.RefreshSeconds}}{{else}}60{{end}}" disabled><option value="0">Manual only</option><option value="1">Live (every second)</option><option value="15">Every 15 seconds</option><option value="30">Every 30 seconds</option><option value="60" selected>Every minute</option><option value="120">Every 2 minutes</option><option value="300">Every 5 minutes</option></select></span></label><button type="button" id="refresh-now">Update usage now</button><span class="history"><button type="button" id="undo" title="Nothing to undo" aria-keyshortcuts="Control+Z" disabled><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 14 4 9l5-5"/><path d="M4 9h11a5 5 0 0 1 0 10h-3"/></svg>Undo</button><button type="button" id="redo" title="Nothing to redo" aria-keyshortcuts="Control+Shift+Z" disabled><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m15 14 5-5-5-5"/><path d="M20 9H9a5 5 0 0 0 0 10h3"/></svg>Redo</button></span><span class="sub">Fresh provider usage. Limit saves apply immediately.</span><span id="refresh-note" role="status" aria-live="polite"></span></div>
<noscript><p class="warn">Enable JavaScript for automatic updates and limit editing.</p></noscript>
<p id="msg" class="msg" role="status" aria-live="polite" hidden></p>
<form id="keyform" class="keyform" hidden><label>Management key <input type="password" autocomplete="current-password" required></label><button type="submit">Use key</button><span class="sub">Kept only for this browser tab.</span></form>
<main id="status-content"{{with .Status}} data-config="{{.ConfigJSON}}" data-pending-limits="{{.PendingLimitFields}}" data-poll-request="{{.UsageRefreshRequest}}" data-apply-errors="{{len .Errors}}"{{end}}>{{if .Problem}}<p class="warn">{{.Problem}}</p>{{else}}{{with .Status}}
{{if $.Stale}}<p class="warn">The last run is more than 15 minutes old; the controller may be stopped.</p>{{end}}
{{range .Errors}}<p class="warn">{{.}}</p>{{end}}
{{range .Providers}}{{$prov := .}}<div data-key="provider-{{.Name}}"><div class="prov"><h2>{{.Name}}</h2><span class="sub">New conversations start on <b>{{.Preferred}}</b> · {{.Summary}}</span>{{if gt (len .Accounts) 1}}<span class="order-note">{{if .ManualOrder}}Your order <span class="seg" role="group" aria-label="How your order is followed"><button type="button" class="order-mode" data-mode-field="{{.OrderModeField}}" data-mode="strict" aria-pressed="{{ne .OrderMode "preferred"}}" aria-describedby="tip-strict-{{.Name}}" disabled>Strict</button><span class="tip" role="tooltip" id="tip-strict-{{.Name}}"><b>Strict:</b> follows your order exactly.<span class="eg">Example: {{.ExampleFirst}} takes every new conversation until it is under the 5-hour headroom, used up or cooling down. Then {{.ExampleOther}} takes over, and {{.ExampleFirst}} comes back when its 5-hour window resets. That holds even if {{.ExampleOther}}'s weekly allowance runs out unused.</span></span><button type="button" class="order-mode" data-mode-field="{{.OrderModeField}}" data-mode="preferred" aria-pressed="{{eq .OrderMode "preferred"}}" aria-describedby="tip-preferred-{{.Name}}" disabled>Preferred</button><span class="tip" role="tooltip" id="tip-preferred-{{.Name}}"><b>Preferred:</b> follows your order unless that would waste allowance.<span class="eg">Example: in a quiet week, {{.ExampleOther}} still has 29% left on Tuesday and its week ends Thursday. Following your order, part of that would expire unused, so {{.ExampleOther}} takes new conversations until the rest is forecast to be used, then {{.ExampleFirst}} again.</span><span class="eg">In a busy week, when everything gets used anyway, it works like Strict. It learns your usage for 3 days first.</span></span></span> · <button type="button" class="link order-reset" data-order-fields="{{.FirstChoiceField}},{{.WeeklyChoiceField}}" disabled><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 16v4M17 18h4"/></svg>Use automatic order</button>{{else}}Automatic order · drag an account below to set yours{{end}}</span>{{end}}</div>
{{with .ResetWatch}}{{if ne .State "quiet"}}<div class="watch {{.State}}" data-key="reset-watch"><svg class="bell" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg><div class="wtext"><span class="wh">{{if .URL}}<a href="{{.URL}}" target="_blank" rel="noopener noreferrer">{{template "watchhead" .}}</a>{{else}}{{template "watchhead" .}}{{end}}</span>{{if or .Effect .Warning}} <span class="wd">{{with .Effect}}{{.}}{{end}}{{if .Expected}}, expected by {{template "time" (dict "ISO" .Expected "F" "moment" "Text" .ExpectedText)}} (<time class="left" datetime="{{.Expected}}" data-f="until">{{.Countdown}}</time>){{end}}{{if .Effect}}.{{end}}{{with .Warning}} {{.}}{{end}}</span>{{end}}</div>{{if .Sources}}<div class="wsrc">{{range .Sources}}<span class="src {{.State}}" title="{{.Name}}: {{.Title}}"><i aria-hidden="true"></i>{{.Name}}</span>{{end}}</div>{{end}}</div>{{end}}{{end}}
{{if and (gt (len .Accounts) 1) .Orders}}<div class="orders" data-choices="{{join .Choices}}">{{range .Orders}}{{$label := .Label}}<div class="olist" data-key="order-{{.Field}}" data-order-field="{{.Field}}"><div class="otitle"><span>{{.Label}}</span><span class="hint" hidden>drag to reorder · drop onto a row to share it</span></div><div class="tiers">{{range $i, $t := .Tiers}}<div class="tier{{if gt (len $t) 1}} shared{{end}}" data-key="place-{{inc $i}}"><span class="place">{{inc $i}}</span><div class="chips">{{range $t}}<span class="chip{{if .Chosen}} chosen{{end}}" data-key="{{.Account}}" data-account="{{.Account}}" tabindex="0" role="button" aria-label="{{.Account}}, place {{inc $i}} in the {{$label}} order; drag or press the up and down arrow keys to move"{{if .Chosen}} title="New conversations start here"{{end}}><span class="grip" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i></span>{{.Account}}{{with .State}} <small>{{.}}</small>{{end}}</span>{{end}}</div></div>{{end}}</div></div>{{end}}</div>{{end}}
{{with .Only}}{{if .Account}}<div class="only-banner" data-key="only"><span>Only <b>{{.Account}}</b> is used{{if eq .Mode "time"}} until {{template "time" (dict "ISO" .Until "F" "moment" "Text" .UntilText)}}{{else if eq .Mode "used-up"}} until it is used up{{else}} until you switch it off{{end}}; the other accounts are paused.</span><button type="button" class="abtn only-stop" data-field="{{.Field}}" data-until-field="{{.UntilField}}" disabled>Use all accounts</button></div>{{end}}{{end}}
<div class="accts">{{range .Accounts}}
<section data-key="{{.Account}}" class="acct{{if .Preferred}} pref{{end}}{{if not .Enabled}} disabled{{end}}"{{with .Enable}} data-enable-nonce="{{.Nonce}}" data-enable-result="{{.Result}}" data-enable-ok="{{.OK}}"{{end}}>
<div class="head"><div class="name"{{if .Preferred}} title="Selected for new conversations"{{end}}>{{.Account}}</div><button type="button" class="rename-btn" aria-label="Rename {{.Account}}" title="Rename" hidden><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20h4L19 9l-4-4L4 16v4z"/><path d="m13.5 6.5 4 4"/></svg></button><form class="rename" data-old="{{.Account}}" hidden><input type="text" value="{{.Account}}" maxlength="40" spellcheck="false" autocomplete="off" aria-label="New name for {{.Account}}"><button type="submit">Save</button><button type="button" class="cancel">Cancel</button></form>{{$on := or .Enabled .Stopped}}<label class="acct-switch{{if $on}} on{{end}}" title="{{if $on}}On: in rotation. Switch off to stop using {{.Account}} until you switch it on again.{{else}}Off: not used. Switch on to put {{.Account}} back into rotation.{{end}}"><span class="sw-state">{{if $on}}On{{else}}Off{{end}}</span><input type="checkbox" class="acct-on" role="switch" data-account="{{.Account}}"{{if $on}} checked{{end}} aria-label="{{.Account}} in rotation" disabled></label></div>
{{template "meter" (dict "Label" "5-hour window" "W" (width .FivePct) "L" (width .LimitPct) "At" .FiveAt "ISO" .FiveISO "In" .FiveIn "Limit" .FiveLimit "Account" .Account "Pace" .FivePace)}}
{{template "meter" (dict "Label" "Weekly" "W" (width .WeekPct) "L" (width .LimitPct) "At" .WeekAt "ISO" .WeekISO "In" .WeekIn "Limit" .WeekLimit "Account" .Account "Pace" .WeekPace)}}

{{$acct := .Account}}{{with .Banked}}<div class="banked" data-key="banked" data-banked-nonce="{{.Nonce}}">{{if .Available}}<span class="bcount">{{.Available}} banked reset{{if gt .Available 1}}s{{end}}{{if .Expires}} <span class="bexp">expires {{template "time" (dict "ISO" .Expires "F" "moment" "Text" .ExpiresText)}}</span>{{end}}</span><button type="button" class="banked-use" data-account="{{$acct}}" data-usable="{{.Usable}}"{{if not .Usable}} title="{{.Why}}"{{end}} disabled>Use</button>{{if and (not .Usable) .Why}}<span class="bwhy">{{.Why}}</span>{{end}}{{end}}{{if .Result}}<span class="bresult{{if .Spent}} spent{{end}}">{{.Result}}</span>{{end}}</div>{{end}}
{{if and (gt (len $prov.Accounts) 1) (ne $prov.Only.Account .Account) (or .Enabled .OnlyHeld)}}<details class="only-pick" data-key="only-pick"><summary>Use only this account</summary><form class="only" data-account="{{.Account}}" data-field="{{$prov.Only.Field}}" data-until-field="{{$prov.Only.UntilField}}"><select aria-label="How long to use only {{.Account}}" disabled><option value="open">until I switch it off</option><option value="used-up">until it is used up</option><option value="time">until a time</option></select><input type="time" class="only-time" value="07:00" step="60" aria-label="Use only {{.Account}} until" hidden disabled><button type="submit" class="abtn primary" disabled>Use only</button></form></details>{{end}}
{{if and (not .Enabled) (not .Stopped)}}{{template "access" .}}{{else if or .Stopped .Note (eq .Class "cooling")}}<div class="foot">{{if .Stopped}}<span>{{if .OnlyHeld}}Paused while another account is used only{{else}}Paused at limit{{end}}</span>{{range .Reasons}}<span class="why">{{.}}</span>{{end}}{{else if eq .Class "cooling"}}{{range .Reasons}}<span class="why">{{.}}</span>{{end}}{{end}}{{if .Note}}<span class="why">{{.Note}}</span>{{end}}</div>{{end}}
</section>{{end}}</div></div>{{end}}
<details id="routing-settings" class="routing-settings"><summary>Routing settings <span class="settings-hint">Account selection and switching rules</span></summary>
<div class="rules">{{range .Options}}<div data-key="{{.Label}}" class="rule {{if .On}}on{{else}}off{{end}}"><div class="top"><span>{{.Label}}</span>{{if .Field}}<button type="button" class="state" data-field="{{.Field}}" aria-pressed="{{.On}}" aria-label="{{.Label}}" disabled>{{if .On}}On{{else}}Off{{end}}</button>{{else}}<span class="state">{{if .On}}On{{else}}Off{{end}}</span>{{end}}</div>{{if .Inputs}}<form class="setting" data-key="{{.Label}} settings">{{range .Inputs}}<span>{{.Before}}</span> <span class="num"><input type="number" data-field="{{.Field}}" data-saved="{{.Value}}" data-default="{{.Default}}" value="{{.Value}}" min="{{.Min}}" max="{{.Max}}" step="1" aria-label="{{.Before}} … {{.After}}" disabled>{{.After}}</span> {{end}}<span class="actions"><button type="submit" hidden disabled>Save</button><button type="button" class="reset" hidden disabled><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg>Reset to default</button></span></form>{{if .Sources}}<details class="sites"><summary><svg class="chev" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>Tracker sites<span class="count">{{siteCount .Sources}}</span></summary><div class="site-list">{{range .Sources}}<div class="site-group{{if .Off}} off{{end}}"><span class="who">{{.Provider}}{{if .Off}} · off{{end}}</span>{{range .Sites}}<a href="{{.URL}}" target="_blank" rel="noopener noreferrer">{{.Name}}</a>{{end}}</div>{{end}}{{with .Note}}<p>{{.}}</p>{{end}}</div></details>{{else}}{{with .Note}}<p>{{.}}</p>{{end}}{{end}}{{else if .Start}}{{if .On}}<div class="start" data-key="start"><span class="seg" role="group" aria-label="When to start a window"><button type="button" class="order-mode" data-mode-field="start_windows_when" data-mode="idle" aria-pressed="{{eq .Start.When "idle"}}" disabled>Always</button><button type="button" class="order-mode" data-mode-field="start_windows_when" data-mode="daily" aria-pressed="{{eq .Start.When "daily"}}" disabled>At a time</button></span>{{if eq .Start.When "daily"}}<label class="start-at">Every day at <input type="time" class="start-time" step="60" value="{{.Start.Time}}" data-saved="{{.Start.Time}}" required disabled></label>{{end}}</div>{{end}}<p>{{.Detail}}</p>{{with .Note}}<p class="problem">{{.}}</p>{{end}}{{else}}<p>{{.Detail}}</p>{{end}}</div>{{end}}</div>
</details>
<details id="table-view"><summary>Table view</summary>{{range .Providers}}<div class="wrap" data-key="{{.Name}}"><table><caption class="sub" style="text-align:left;text-transform:capitalize">{{.Name}}</caption>
<tr><th>Account</th><th class="r">Limit</th><th class="r">Priority</th><th>Class</th><th class="r">5h left</th><th>5h resets</th><th class="r">Week left</th><th>Week resets</th><th>5h pace</th><th>Weekly pace</th><th>Why</th></tr>
{{range .Accounts}}<tr><td>{{.Account}}{{if .Stopped}} (stopped){{else if not .Enabled}} (disabled){{end}}</td><td class="r">{{or .Limit "-"}}</td><td class="r">{{or .Rank "—"}}</td><td>{{.Class}}</td><td class="r">{{.FiveLeft}}</td><td>{{if .FiveAt}}{{template "time" (dict "ISO" .FiveISO "F" "day" "Text" .FiveAt)}}{{if .FiveIn}} ({{.FiveIn}}){{end}}{{else}}-{{end}}</td><td class="r">{{.WeekLeft}}</td><td>{{if .WeekAt}}{{template "time" (dict "ISO" .WeekISO "F" "day" "Text" .WeekAt)}}{{if .WeekIn}} ({{.WeekIn}}){{end}}{{else}}-{{end}}</td><td>{{template "pace" .FivePace}}</td><td>{{template "pace" .WeekPace}}</td><td>{{range .Reasons}}{{.}} {{end}}{{if .Note}}note: {{.Note}}{{end}}</td></tr>{{end}}
</table></div>{{end}}</details>
{{end}}{{end}}</main>
<script>` + pageScript + `</script>
</body></html>`))

func loadStatus(path string, now time.Time) view {
	raw, err := os.ReadFile(path)
	if err != nil {
		return view{Problem: "No status yet: the controller has not written " + path + "."}
	}
	var s status
	if err := json.Unmarshal(raw, &s); err != nil {
		return view{Problem: "The status file could not be read: " + err.Error()}
	}
	v := view{Status: &s}
	if at, err := time.Parse(time.RFC3339Nano, s.At); err != nil || now.Sub(at) > staleAfter {
		v.Stale = true
	}
	return v
}

func render(v view) []byte {
	var out bytes.Buffer
	if err := page.Execute(&out, v); err != nil {
		return []byte("<!doctype html><title>Usage routing</title><p>Page error: " +
			template.HTMLEscapeString(err.Error()) + "</p>")
	}
	return out.Bytes()
}

func renderPage() []byte {
	return render(loadStatus(statusPath, time.Now()))
}
