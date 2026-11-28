'use strict';
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeURL = value => /^https?:\/\//i.test(value || '') ? esc(value) : '';
const cash = value => value == null ? 'nieznany' : Number(value).toLocaleString('pl-PL',{minimumFractionDigits:0,maximumFractionDigits:2}) + ' zł';
const date = value => value ? new Date(value).toLocaleString('pl-PL',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}) : '—';
const conditions = {new:'Nowy',used:'Używany',refurbished:'Odnowiony',damaged:'Uszkodzony',unknown:'Stan nieznany'};
const statuses = {queued:'W kolejce',running:'Wyszukiwanie',completed:'Zakończono',partial:'Częściowe wyniki',failed:'Błąd źródeł',not_started:'Nie uruchomiono',imported:'Import historii',interrupted:'Przerwany',unavailable:'Niedostępny',ok:'Działa'};
const schedulerLabels = {
  starting: ['Uruchamianie harmonogramu…', 'partial'],
  running: ['Harmonogram działa', 'ok'],
  paused: ['Harmonogram wstrzymany', 'partial'],
  retrying: ['Błąd harmonogramu · ponawianie', 'failed'],
  failed: ['Harmonogram nie działa', 'failed'],
  unreachable: ['Nie można sprawdzić harmonogramu', 'unavailable'],
};
let scheduler = null;
let sidebarSignature = '';
let boot = null, selected = null, data = null, historyRun = null, editId = null, formCategory = 'phones', loading = false, tab = 'results';
const selectedOffers = new Set();
let offerPage = null, historyPage = null, offerKey = '', historyKey = '';
let statusRequest = 0, offerRequest = 0, historyRequest = 0;

async function api(path, options={}) {
  const response = await fetch(path, {...options, headers:{'Content-Type':'application/json','X-Local-App':'1',...(options.headers||{})}});
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || 'Nie udało się wykonać operacji.');
  return value;
}
function toast(text){ $('toast').textContent=text; $('toast').style.display='block'; clearTimeout(toast.timer); toast.timer=setTimeout(()=>$('toast').style.display='none',4500); }
function sourceName(id){return boot.sources.find(s=>s.id===id)?.label || id;}
function field(name){return $('searchForm').elements.namedItem(name);}
function empty(title,text){return `<div class="empty"><div class="empty-icon">⌕</div><h3>${esc(title)}</h3><p>${esc(text)}</p></div>`;}
function changeTab(value){tab=value; document.querySelectorAll('[data-tab]').forEach(b=>{b.classList.toggle('active',b.dataset.tab===value);b.setAttribute('aria-selected',b.dataset.tab===value);}); ['results','history','sources'].forEach(v=>$(v+'View').classList.toggle('hidden',v!==value));}

function renderScheduler(status){
  scheduler = status ?? {status:'unreachable', last_checked_at:scheduler?.last_checked_at};
  const [label, color] = schedulerLabels[scheduler.status] ?? schedulerLabels.unreachable;
  const badge = $('schedulerLabel');
  if(badge.textContent!==label)badge.textContent=label;
  badge.className = 'status-tag ' + color;
  const stamp = scheduler.last_checked_at;
  $('schedulerLastCheck').textContent = stamp
    ? 'Ostatnie poprawne sprawdzenie kolejki: ' + new Date(stamp).toLocaleString('pl-PL')
    : scheduler.status === 'unreachable' ? '' : 'Brak poprawnego sprawdzenia kolejki od uruchomienia';
}

async function refreshBootstrap(){
  boot = await api('/api/bootstrap');
  if(selected==null && boot.searches.length) selected=boot.searches[0].id;
  renderSidebar();
  $('globalPause').textContent=boot.monitoring_paused?'▶ Wznów cały monitoring':'Ⅱ Wstrzymaj cały monitoring';
}
function renderSidebar(){
  const signature=JSON.stringify([boot.searches,selected]);
  if(signature===sidebarSignature)return;
  sidebarSignature=signature;
  const row=s=>`<button class="saved-item ${s.id===selected?'active':''}" data-select="${s.id}"><span class="saved-icon">${boot.categories[s.settings.category].icon}</span><span><strong>${esc(s.name)}</strong><small><span class="mini-dot ${s.enabled?'on':''}"></span>${s.enabled?'Co '+s.interval_minutes+' min':'Monitoring wstrzymany'} · ${s.count} ofert</small></span></button>`;
  $('savedSearches').innerHTML=boot.searches.filter(s=>s.saved).map(row).join('') || '<p class="muted" style="font-size:11px;padding:10px">Zapisz swoje pierwsze wyszukiwanie.</p>';
  $('recentSearches').innerHTML=boot.searches.filter(s=>!s.saved).slice(0,8).map(row).join('');
  $('searchCount').textContent=boot.searches.filter(s=>s.saved).length;
}
function selectRun(run){
  historyRun=run;
  selectedOffers.clear();
  offerPage=null;
  offerKey='';
  offerRequest++;
  $('offers').innerHTML='';
  updateCompare();
}
async function selectSearch(sid){
  selected=Number(sid);
  selectRun(null);
  historyPage=null;
  historyKey='';
  historyRequest++;
  $('historyView').innerHTML='';
  renderSidebar();
  await loadSelected();
}
async function loadSelected(){
  const sid=selected, run=historyRun, request=++statusRequest;
  const params=new URLSearchParams();
  if(sid!==null)params.set('search',sid);
  if(run!==null)params.set('run',run);
  const result=await api('/api/panel/status?'+params,{cache:'no-store'});
  if(request!==statusRequest||sid!==selected||run!==historyRun)return;
  renderScheduler(result.scheduler);
  if(!boot||boot.sidebar_revision!==result.sidebar_revision)await refreshBootstrap();
  if(request!==statusRequest||run!==historyRun)return;
  if(sid!==selected)return loadSelected();
  $('globalPause').textContent=result.monitoring_paused?'▶ Wznów cały monitoring':'Ⅱ Wstrzymaj cały monitoring';
  boot.monitoring_paused=result.monitoring_paused;
  if(!sid){renderEmptyApp();return;}
  const activeChanged=!!data?.active!==!!result.active;
  data=result;
  renderHeader();renderProgress();renderSources();
  if(tab==='results'&&offerKey!==resultKey(result))await loadOffers();
  else if(tab==='results'&&activeChanged&&offerPage?.total===0)renderOffers();
  if(tab==='history'&&historyKey!==JSON.stringify([sid,result.history_revision]))await loadHistory();
}

function offerParams(){
  const params=new URLSearchParams();
  for(const [key,id] of Object.entries({q:'filterText',source:'filterSource',condition:'filterCondition',model:'filterModel',sort:'sortBy'})){
    if($(id).value)params.set(key,$(id).value);
  }
  for(const [key,id] of Object.entries({favorite:'favoritesOnly',hidden:'showHidden',older:'showOld',rejected:'showRejected'})){
    if($(id).checked)params.set(key,'1');
  }
  if(historyRun!==null)params.set('run',historyRun);
  return params;
}
function resultKey(status, params=offerParams(), version=null){
  const older=historyRun===null&&(params.has('older')||params.has('favorite'));
  const currentVersion=older?[...status.offers_version,status.matches_revision]:status.offers_version;
  return JSON.stringify([selected,params.toString(),version??currentVersion]);
}
async function loadOffers(offset=0){
  if(!selected||data?.search?.id!==selected||(data.viewed?.id??null)!==historyRun)return;
  const sid=selected, status=data, params=offerParams(), request=++offerRequest;
  const query=params.toString();
  if(offset&&offerKey!==resultKey(status,params,offerPage?.version))offset=0;
  const page=await api(`/api/searches/${sid}/offers?${query}&offset=${offset}`);
  if(request!==offerRequest||sid!==selected||query!==offerParams().toString())return;
  if(offset&&JSON.stringify(offerPage?.version)!==JSON.stringify(page.version))return loadOffers();
  if(params.has('model')&&!page.models.includes(params.get('model'))){
    $('filterModel').value='';
    return loadOffers();
  }
  if(offset)page.offers=[...offerPage.offers,...page.offers];
  offerPage=page;
  for(const id of selectedOffers){
    if(!page.offers.some(offer=>offer.id===id))selectedOffers.delete(id);
  }
  offerKey=resultKey(status,params,page.version);
  renderFilters();
  renderOffers();
}
async function loadHistory(before=null){
  const sid=selected, revision=data.history_revision, request=++historyRequest;
  const page=await api(`/api/searches/${sid}/history${before===null?'':'?before='+before}`);
  if(request!==historyRequest||sid!==selected)return;
  if(before!==null)page.runs=[...historyPage.runs,...page.runs];
  historyPage=page;
  historyKey=JSON.stringify([sid,revision]);
  renderHistory();
}
function renderEmptyApp(){
  $('searchTitle').textContent='Znajdź swoją następną okazję.';
  $('offers').innerHTML=empty('Od czego zaczynamy?','Wybierz produkt i parametry. Przeszukamy dostępne portale i pokażemy, co naprawdę da się porównać.');
  $('editSearch').disabled=true;$('runSearch').disabled=true;$('toggleMonitor').disabled=true;
  renderSources();
}
function renderHeader(){
  const s=data.search, q=s.settings, cat=boot.categories[q.category], r=data.latest;
  $('editSearch').disabled=false; $('toggleMonitor').disabled=false;
  $('searchTitle').textContent=s.name;
  $('searchSubtitle').textContent=`${cat.label} · ${q.query}${q.alternatives?' i wskazane alternatywy':''}`;
  $('searchChips').innerHTML=[`${cash(q.budget_min)} – ${cash(q.budget_max)}`,q.condition==='any'?'Sprawne / stan nieznany':conditions[q.condition],q.location||'Cała Polska',q.delivery==='any'?'Dowolna dostawa':q.delivery==='shipping'?'Wysyłka':'Odbiór osobisty',...Object.entries(q.requirements).map(([k,v])=>`${cat.fields[k]} ${v.op==='gte'?'≥':v.op==='lte'?'≤':v.op==='contains'?'zawiera':'='} ${v.value}`)].map(t=>`<span class="chip">${esc(t)}</span>`).join('');
  renderSearchMonitoring();
  $('statOffers').textContent=r?.accepted??'—'; $('statNew').textContent=r?.new_count??'—'; $('statChanged').textContent=r?.changed_count??'—';
  $('statSources').textContent=r?.sources?.length?`${r.sources.filter(s=>['ok','partial'].includes(s.status)).length}/${r.sources.length}`:'—';
  $('runSearch').disabled=!!data.active;
  $('runSearch').textContent=data.active?'◌ Wyszukiwanie…':'↻ Szukaj teraz';
  $('backToLive').classList.toggle('hidden',historyRun===null);
  const notices=[];
  if(historyRun)notices.push('Oglądasz historyczny cykl. Parametry i oceny pochodzą z chwili tego sprawdzenia.');
  if(data.settings_changed)notices.push('Ustawienia zostały zmienione. Uruchom wyszukiwanie, aby otrzymać aktualne dopasowania. Starsze wyniki są dostępne w historii.');
  if(r?.status==='imported')notices.push('To zachowana historia poprzedniego skryptu. Oferty nie zostały teraz sprawdzone. Uruchom wyszukiwanie, aby pobrać aktualne wyniki.');
  if(r?.status==='partial')notices.push('Część źródeł była niedostępna. Wyniki z pozostałych portali są dostępne; szczegóły znajdziesz w „Stan portali”.');
  if(r?.status==='failed')notices.push('Cykl zakończył się błędem. Sprawdź stan źródeł. Starsze wyniki nie są oznaczane jako świeżo sprawdzone. '+(r.error||''));
  $('notice').textContent=notices.join(' '); $('notice').classList.toggle('hidden',!notices.length);
  $('exportLink').href=`/api/searches/${selected}/export.csv${historyRun?'?run='+historyRun:''}`;
}
function renderSearchMonitoring(){
  const search = data.search;
  const active = search.enabled && scheduler?.status === 'running';
  $('monitorLabel').textContent=search.enabled?`Monitoring co ${search.interval_minutes} min`:'Monitoring wyłączony dla tego wyszukiwania';
  $('monitorDot').style.background=active?'#168467':'#a7b0bc';
  $('nextRun').textContent=active&&search.next_run?'Następne sprawdzenie: '+date(search.next_run):'';
  $('toggleMonitor').textContent=search.enabled?'Ⅱ Wstrzymaj':'▶ '+(search.saved?'Wznów monitoring':'Zapisz i monitoruj');
}
function currentRun(){return data?.viewed||data?.active||data?.latest;}
function renderProgress(){
  const r=data?.active, active=!!r;
  $('progressBox').classList.toggle('hidden',!active);
  if(!active)return;
  const sources=r?.sources||[], done=sources.filter(s=>!['running','queued'].includes(s.status)).length;
  $('progressText').textContent=sources.find(s=>s.status==='running')?.message||'Analizowanie i zapisywanie wyników…';
  $('progressCount').textContent=`${done}/${sources.length} źródeł · pobrano ${sources.reduce((n,s)=>n+s.fetched,0)} ofert`;
  $('progressFill').style.width=(sources.length?Math.max(8,done/sources.length*100):8)+'%';
}
function renderSources(){
  const r=currentRun();
  $('sourceBadges').innerHTML=(r?.sources||[]).map(s=>`<span><span class="dot" style="background:${['ok','partial'].includes(s.status)?'#168467':['running','queued'].includes(s.status)?'#e8aa3d':'#c5cbd3'}"></span>${esc(sourceName(s.source))}</span>`).join('');
  $('sourcesView').innerHTML='<div class="source-grid">'+boot.sources.map(source=>{
    const status=r?.sources.find(s=>s.source===source.id);
    return `<article class="source-card"><h3>${esc(source.label)} <span class="status-tag ${esc(status?.status||(!source.available?'unavailable':''))}">${esc(statuses[status?.status]||(!source.available?'Niedostępny':'Dostępny adapter'))}</span></h3><p>${esc(status?.message||source.reason)}</p>${status?`<p>Pobrano: <b>${status.fetched}</b> · Spełnia wymagania: <b>${status.accepted}</b></p><small>Ostatnie sprawdzenie: ${date(status.checked_at)}</small>`:(source.available?'<small>Aktualny dostęp jest sprawdzany przy wyszukiwaniu.</small>':'<small>Data testu dostępności: 27.10.2026.</small>')}</article>`;
  }).join('')+'</div>';
}
function renderHistory(){
  if(!historyPage.runs.length){$('historyView').innerHTML=empty('Jeszcze bez historii','Uruchom wyszukiwanie, a każdy jego cykl pojawi się tutaj.');return;}
  $('historyView').innerHTML=`<div class="table-wrap"><table class="history-table"><thead><tr><th>Sprawdzenie</th><th>Stan</th><th>Pasujące / odczytane</th><th>Nowe / zmiany</th><th>Wyniki i podsumowanie</th></tr></thead><tbody>${historyPage.runs.map(r=>`<tr><td>${date(r.started_at)}<br><small class="muted">Cykl #${r.id}</small></td><td><span class="status-tag ${esc(r.status)}">${esc(statuses[r.status]||r.status)}</span></td><td>${r.accepted} / ${r.total}</td><td>${r.new_count} / ${r.changed_count}</td><td><button class="text-button" data-history="${r.id}">Pokaż oferty</button>${r.summary_path?`<br><a class="text-button" href="/api/runs/${r.id}/summary">↓ Podsumowanie .md</a>`:''}</td></tr>`).join('')}</tbody></table></div>${historyPage.next_before!==null?'<button class="secondary small" id="moreHistory">Pokaż starsze cykle</button>':''}`;
}
function renderFilters(){
  const previousSource=$('filterSource').value,previousModel=$('filterModel').value;
  $('filterSource').innerHTML='<option value="">Wszystkie źródła</option>'+boot.sources.map(s=>`<option value="${s.id}">${esc(s.label)}</option>`).join('');$('filterSource').value=previousSource;
  const models=offerPage.models;
  $('filterModel').innerHTML='<option value="">Każdy model</option>'+models.map(m=>`<option value="${esc(m)}">${esc(m)}</option>`).join('');if(models.includes(previousModel))$('filterModel').value=previousModel;
}
function image(o){return o.image_url?`<img class="offer-image" loading="lazy" referrerpolicy="no-referrer" src="${safeURL(o.image_url)}" alt="Zdjęcie z ogłoszenia: ${esc(o.title)}">`:`<div class="offer-image image-placeholder" aria-label="Brak zdjęcia">${boot.categories[data.search.settings.category].icon}</div>`;}
function renderOffers(){
  if(!offerPage)return;
  const values=offerPage.offers, category=data.viewed?.settings.category||data.search.settings.category, fields=boot.categories[category].fields;
  $('offerBadge').textContent=offerPage.total;
  $('resultsCaption').textContent=`${offerPage.total} ofert po filtrach · ${historyRun?'cykl #'+historyRun:'ostatnie zakończone sprawdzenie: '+date(data.latest?.finished_at)}${values.length?' · oceny oparte na treści ogłoszeń':''}`;
  if(!values.length){$('offers').innerHTML=empty(data.active?'Szukamy pasujących ofert…':'Brak ofert dla wybranych warunków',data.active?'Wyniki pojawią się po zakończeniu sprawdzania źródeł.':'Sprawdź filtry, odrzucone oferty i stan portali. Wymagania obowiązkowe eliminują również oferty bez potrzebnej informacji.');updateCompare();return;}
  $('offers').innerHTML=values.map(o=>{
    const e=o.evaluation,stale=!historyRun&&o.last_run_id!==data.latest?.id;
    const model=o.specs.model||'Model nieznany';
    const specs=Object.entries(o.specs).filter(([k])=>k!=='model').slice(0,5).map(([k,v])=>`${fields[k]||k}: ${v}`);
    let badge='Brak podstawy ceny odniesienia', badgeType='';
    if(e.reference){badge=`${e.reference.n} porównywalnych · mediana ${cash(e.reference.median)}`;badgeType=e.value_score>=65?'good':'';}
    if(e.risks.some(r=>r.includes('Cena znacznie'))){badge='Bardzo niska cena · sprawdź przyczynę';badgeType='risk';}
    const firstNew=data.latest?.status!=='imported'&&o.first_seen===o.checked_at;
    return `<article class="offer-card ${o.hidden?'is-hidden':''} ${!e.accepted?'is-rejected':''}" data-offer="${o.id}"><label><input type="checkbox" class="compare-check" data-compare="${o.id}" ${selectedOffers.has(o.id)?'checked':''} aria-label="Porównaj ${esc(o.title)}"></label>${image(o)}<div><div class="source-line"><span class="source-logo ${o.source}">${esc(sourceName(o.source))}</span><span>· ${esc(conditions[o.condition])}</span>${firstNew?'<span class="new-badge">NOWA</span>':''}${stale?'<span class="new-badge">STARSZY WYNIK</span>':''}</div><a class="offer-title" target="_blank" rel="noopener noreferrer" href="${safeURL(o.url)}">${esc(o.title)}</a><div class="offer-model">${esc(model)} · ${e.completeness}% znanych parametrów</div><div class="spec-chips">${specs.map(t=>`<span>${esc(t)}</span>`).join('')}${!specs.length?'<span>Parametry nieznane</span>':''}</div><div class="offer-meta"><span>⌖ ${esc(o.location||'Lokalizacja nieznana')}</span><span>◷ Sprawdzono ${date(o.checked_at)}</span></div></div><div class="price-side"><div><div class="offer-price">${cash(o.price)}</div><div class="offer-total">${o.total_cost==null?'Całkowity: nieznany koszt dostawy / opłat':'Całkowity: '+cash(o.total_cost)}</div>${o.price_change?`<p class="delta" style="color:${o.price_change<0?'#168467':'#a1723c'}">${o.price_change<0?'↘':'↗'} ${cash(Math.abs(o.price_change))} od poprzedniej zmiany</p>`:''}<div class="assessment-badge ${badgeType}">${esc(badge)}</div></div><div class="offer-actions"><button class="icon-button ${o.favorite?'favorited':''}" data-favorite="${o.id}" title="${o.favorite?'Usuń z ulubionych':'Dodaj do ulubionych'}" aria-label="${o.favorite?'Usuń z ulubionych':'Dodaj do ulubionych'}">${o.favorite?'♥':'♡'}</button><button class="icon-button" data-hide="${o.id}" title="${o.hidden?'Przywróć ofertę':'Ukryj ofertę'}" aria-label="${o.hidden?'Przywróć ofertę':'Ukryj ofertę'}">${o.hidden?'↶':'×'}</button><a class="offer-link" target="_blank" rel="noopener noreferrer" href="${safeURL(o.url)}">Oferta ↗</a></div></div><details class="offer-details"><summary>${!e.accepted?'<span class="rejection">Odrzucona · '+e.rejections.length+' niespełnionych wymagań</span>':`Dlaczego ta oferta? · ${e.risks.length} ryzyk · ${e.missing.length} brakujących informacji`}</summary><div class="details-content"><div><strong>Ocena i porównanie</strong><ul>${e.explanation.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>${!e.reference?'<p>Za mało innych ofert o tej samej kompletnej konfiguracji i stanie (minimum 5).</p>':''}${e.reference?`<p>Podstawa: ${esc(e.reference.basis)}. Konfiguracja: ${esc(Object.values(e.reference.configuration).join(' / '))}. Stan: ${conditions[e.reference.condition]}.</p>`:''}</div><div><strong>Ryzyka i brak danych</strong><ul>${e.risks.map(x=>`<li class="risk-text">${esc(x)}</li>`).join('')}${e.missing.map(x=>`<li>Nieznane: ${esc(x)}</li>`).join('')}</ul></div>${e.rejections.length?`<div class="wide rejection"><strong>Wymagania, których oferta nie spełnia</strong><ul>${e.rejections.map(x=>`<li>${esc(x)}</li>`).join('')}</ul></div>`:''}<div class="wide"><strong>Dane z ogłoszenia</strong><p>Model i parametry to rozpoznane deklaracje, nie wynik weryfikacji urządzenia.</p><p>Koszty: dostawa ${cash(o.shipping_cost)}; opłaty ${cash(o.fees)}.</p><details><summary>Odczytany opis / karta oferty</summary><p class="description">${esc(o.description)}</p></details><button class="text-button" data-prices="${o.id}">Pokaż historię cen →</button><div id="prices-${o.id}" class="price-history"></div></div></div></details></article>`;
  }).join('')+(offerPage.next_offset!==null?'<button class="secondary" id="showMore">Pokaż kolejne oferty</button>':'');
  updateCompare();
}
function updateCompare(){$('compareButton').textContent=`Porównaj (${selectedOffers.size}/4)`;$('compareButton').disabled=selectedOffers.size<2;}
function compare(){
  const offers=offerPage.offers.filter(o=>selectedOffers.has(o.id)),cat=boot.categories[data.viewed?.settings.category||data.search.settings.category];
  const modelKeys=offers.map(o=>JSON.stringify([o.specs,o.condition]));
  const notice=new Set(modelKeys).size>1?'Wybrane oferty mają różne konfiguracje lub brakujące dane. Porównuj je jako alternatywy; nie stanowią jednej próby do wyliczania ceny odniesienia.':'Parametry są zgodne według deklaracji sprzedawców. Stan i kompletność nadal wymagają sprawdzenia.';
  const row=(name,values)=>`<tr><th>${esc(name)}</th>${values.map(v=>`<td>${v}</td>`).join('')}</tr>`;
  $('comparisonContent').innerHTML=`<p class="compare-notice">${esc(notice)}</p><table class="compare-table"><tbody>${row('Oferta',offers.map(o=>`${image(o)}<a target="_blank" rel="noopener noreferrer" href="${safeURL(o.url)}"><b>${esc(o.title)}</b> ↗</a>`))}${row('Cena urządzenia',offers.map(o=>`<b>${cash(o.price)}</b>`))}${row('Koszt całkowity',offers.map(o=>cash(o.total_cost)))}${Object.entries(cat.fields).map(([k,label])=>row(label,offers.map(o=>esc(o.specs[k]??'Nieznany')))).join('')}${row('Stan',offers.map(o=>esc(conditions[o.condition])))}${row('Źródło / lokalizacja',offers.map(o=>`${esc(sourceName(o.source))}<br>${esc(o.location||'Nieznana')}`))}${row('Ryzyka',offers.map(o=>o.evaluation.risks.map(esc).join('<br>')||'Brak rozpoznanych w treści'))}${row('Brak danych',offers.map(o=>o.evaluation.missing.map(esc).join('<br>')||'Brak'))}${row('Ostatnie sprawdzenie',offers.map(o=>date(o.checked_at)))}</tbody></table>`;
  $('compareDialog').showModal();
}
function renderFormCategory(requirements={}){
  $('categoryButtons').innerHTML=Object.entries(boot.categories).map(([id,c])=>`<button type="button" class="category-button ${id===formCategory?'selected':''}" data-category="${id}"><span>${c.icon}</span>${esc(c.label)}</button>`).join('');
  const numeric=['storage_gb','ram_gb','battery_pct','screen_inches','refresh_hz','controllers'];
  $('requirements').innerHTML=Object.entries(boot.categories[formCategory].fields).map(([key,label])=>`<label class="req-row">${esc(label)}<div><select data-operator="${key}" aria-label="Operator ${esc(label)}"><option value="eq">równe</option><option value="contains">zawiera</option>${numeric.includes(key)?'<option value="gte">min.</option><option value="lte">maks.</option>':''}</select><input data-require="${key}" aria-label="Wymagane ${esc(label)}" placeholder="Nie wymagaj" value="${esc(requirements[key]?.value??'')}"></div></label>`).join('');
  Object.entries(requirements).forEach(([k,r])=>{const element=document.querySelector(`[data-operator="${k}"]`);if(element)element.value=r.op;});
}
function showForm(edit=false){
  $('searchForm').reset();$('formError').textContent='';editId=edit?selected:null;
  const search=edit?data.search:null,settings=search?.settings||{};
  formCategory=settings.category||'phones';renderFormCategory(settings.requirements||{});
  $('dialogTitle').textContent=edit?'Ustawienia wyszukiwania':'Czego szukasz?';
  for(const [key,value] of Object.entries(settings)){const el=field(key);if(el){if(el.type==='checkbox')el.checked=!!value;else el.value=value;}}
  if(search){field('name').value=search.name;field('interval_minutes').value=search.interval_minutes;}
  $('formSources').innerHTML=boot.sources.map(s=>`<label class="portal-option ${!s.available?'disabled':''}"><input type="checkbox" data-source="${s.id}" ${!s.available?'disabled':''} ${(settings.sources||['olx','allegro_lokalnie']).includes(s.id)&&s.available?'checked':''}><span>${esc(s.label)}<small>${esc(!s.available?s.reason:'Publiczne oferty · bez klucza API')}</small></span></label>`).join('');
  $('searchDialog').showModal();
}
async function submitForm(monitor){
  if(!$('searchForm').reportValidity())return;
  $('formError').textContent='';$('submitSearch').disabled=true;$('saveMonitor').disabled=true;
  try{
    const settings={category:formCategory,sources:[...document.querySelectorAll('[data-source]:checked')].map(e=>e.dataset.source),requirements:{}};
    ['query','budget_min','budget_max','condition','delivery','location','preferences','alternatives','excluded_words','required_words'].forEach(k=>settings[k]=field(k).value);
    ['require_total_known','allow_damaged'].forEach(k=>settings[k]=field(k).checked);
    document.querySelectorAll('[data-require]').forEach(e=>{if(e.value.trim())settings.requirements[e.dataset.require]={op:document.querySelector(`[data-operator="${e.dataset.require}"]`).value,value:e.value.trim()};});
    const body={settings,name:field('name').value||settings.query,saved:monitor||!!(editId&&data.search.saved),enabled:monitor||!!(editId&&data.search.enabled),interval_minutes:field('interval_minutes').value};
    const result=await api(editId?`/api/searches/${editId}`:'/api/searches',{method:editId?'PATCH':'POST',body:JSON.stringify(body)});
    await api(`/api/searches/${result.id}/run`,{method:'POST',body:'{}'});
    $('searchDialog').close();changeTab('results');await selectSearch(result.id);toast(monitor?'Wyszukiwanie zapisane. Monitoring uruchomiony.':'Wyszukiwanie rozpoczęte.');
  }catch(error){$('formError').textContent=error.message;}finally{$('submitSearch').disabled=false;$('saveMonitor').disabled=false;}
}

$('newSearch').onclick=()=>showForm();$('editSearch').onclick=()=>showForm(true);$('closeSearch').onclick=()=>$('searchDialog').close();$('closeCompare').onclick=()=>$('compareDialog').close();
$('searchForm').onsubmit=e=>{e.preventDefault();submitForm(false);};$('saveMonitor').onclick=()=>submitForm(true);
$('runSearch').onclick=async()=>{try{if(historyRun!==null)selectRun(null);await api(`/api/searches/${selected}/run`,{method:'POST',body:'{}'});changeTab('results');await loadSelected();}catch(e){toast(e.message);}};
$('toggleMonitor').onclick=async()=>{try{const enabled=!data.search.enabled;await api(`/api/searches/${selected}`,{method:'PATCH',body:JSON.stringify({enabled,saved:true})});await loadSelected();toast(enabled?'Monitoring wznowiony.':'Monitoring wstrzymany. Rozpoczęty cykl dokończy się.');}catch(e){toast(e.message);}};
$('globalPause').onclick=async()=>{try{await api('/api/monitoring',{method:'POST',body:JSON.stringify({paused:!boot.monitoring_paused})});await loadSelected();}catch(e){toast(e.message);}};
$('compareButton').onclick=compare;
const applyFilters=()=>loadOffers().catch(e=>toast(e.message));
let filterTimer;
$('filterText').addEventListener('input',()=>{
  clearTimeout(filterTimer);
  filterTimer=setTimeout(applyFilters,200);
});
for(const id of ['filterSource','filterCondition','filterModel','sortBy','favoritesOnly','showHidden','showOld','showRejected']){
  $(id).addEventListener('change',()=>{clearTimeout(filterTimer);applyFilters();});
}
document.addEventListener('click',async event=>{
  const button=event.target.closest('button');if(!button)return;
  try{
    if(button.dataset.select)await selectSearch(button.dataset.select);
    if(button.dataset.tab){changeTab(button.dataset.tab);await loadSelected();}
    if(button.dataset.category){formCategory=button.dataset.category;renderFormCategory();field('query').placeholder=boot.categories[formCategory].example;}
    if(button.dataset.favorite||button.dataset.hide){const id=Number(button.dataset.favorite||button.dataset.hide),offer=offerPage.offers.find(o=>o.id===id);await api(`/api/searches/${selected}/offers/${id}`,{method:'PATCH',body:JSON.stringify(button.dataset.favorite?{favorite:!offer.favorite}:{hidden:!offer.hidden})});await loadSelected();}
    if(button.dataset.prices){
      const id=Number(button.dataset.prices);
      const offer=offerPage.offers.find(o=>o.id===id);
      const target=$('prices-'+id);
      const prices=await api(`/api/offers/${id}/prices?run=${offer.last_run_id}`);
      target.innerHTML=prices.length?prices.map(p=>`<p>${date(p.checked_at)} · ${cash(p.price)} · dostawa ${cash(p.shipping_cost)} · opłaty ${cash(p.fees)}</p>`).join(''):'Brak historii.';
    }
    if(button.dataset.history){selectRun(Number(button.dataset.history));changeTab('results');await loadSelected();}
    if(button.id==='backToLive'){selectRun(null);changeTab('results');await loadSelected();}
    if(button.id==='showMore'||button.id==='moreHistory'){
      button.disabled=true;
      try{
        if(button.id==='showMore')await loadOffers(offerPage.next_offset);
        else await loadHistory(historyPage.next_before);
      }finally{button.disabled=false;}
    }
  }catch(error){toast(error.message);}
});
document.addEventListener('change',event=>{if(event.target.dataset.compare){const id=Number(event.target.dataset.compare);if(event.target.checked){if(selectedOffers.size>=4){event.target.checked=false;toast('Wybierz maksymalnie 4 oferty.');return;}selectedOffers.add(id);}else selectedOffers.delete(id);updateCompare();}});
document.addEventListener('error',event=>{if(event.target.tagName==='IMG'){const placeholder=document.createElement('div');placeholder.className='offer-image image-placeholder';placeholder.textContent='▣';placeholder.setAttribute('aria-label','Zdjęcie niedostępne');event.target.replaceWith(placeholder);}},true);
async function init(){try{await refreshBootstrap();await loadSelected();}catch(e){renderScheduler(null);toast(e.message);$('offers').innerHTML=empty('Nie można połączyć z aplikacją',e.message);}}
init();
setInterval(async()=>{
  if(document.hidden||loading)return;
  loading=true;
  try{await loadSelected();}
  catch(e){renderScheduler(null);if(data)renderSearchMonitoring();toast('Nie można odświeżyć panelu.');}
  finally{loading=false;}
},4000);
