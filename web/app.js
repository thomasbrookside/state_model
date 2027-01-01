const DATA = 'data/';
const stateNames = {"01":"Alabama","02":"Alaska","04":"Arizona","05":"Arkansas","06":"California","08":"Colorado","09":"Connecticut","10":"Delaware","11":"District of Columbia","12":"Florida","13":"Georgia","15":"Hawaii","16":"Idaho","17":"Illinois","18":"Indiana","19":"Iowa","20":"Kansas","21":"Kentucky","22":"Louisiana","23":"Maine","24":"Maryland","25":"Massachusetts","26":"Michigan","27":"Minnesota","28":"Mississippi","29":"Missouri","30":"Montana","31":"Nebraska","32":"Nevada","33":"New Hampshire","34":"New Jersey","35":"New Mexico","36":"New York","37":"North Carolina","38":"North Dakota","39":"Ohio","40":"Oklahoma","41":"Oregon","42":"Pennsylvania","44":"Rhode Island","45":"South Carolina","46":"South Dakota","47":"Tennessee","48":"Texas","49":"Utah","50":"Vermont","51":"Virginia","53":"Washington","54":"West Virginia","55":"Wisconsin","56":"Wyoming","60":"American Samoa","66":"Guam","69":"Northern Mariana Islands","72":"Puerto Rico","78":"U.S. Virgin Islands"};
const stateByName = Object.fromEntries(Object.entries(stateNames).map(([k,v])=>[v.toLowerCase(),k]));
const params = new URLSearchParams(location.search);
const page = document.body.dataset.page;
const openedYear = new Date().getFullYear();
let choices = [], states = [], counties = [], stateYears = [], countyYears = [], locations = [], locationsCache = new Map(), boundaries = null, stateOutline = null, map = null, shapeLayer = null, locationLayer = null, selectedYear = null, playTimer = null;
let stateCode = params.get('state') || '01', countyCode = params.get('county') || '';
let measureKey = params.get('measure') || '';
const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat('en-US', {maximumFractionDigits:2});

function csvRows(text){
  const lines=text.trim().split(/\r?\n/); if(!lines.length)return [];
  const parse=(line)=>{const out=[];let cell='',quoted=false;for(let i=0;i<line.length;i++){const c=line[i];if(c==='"'&&line[i+1]==='"'&&quoted){cell+='"';i++;}else if(c==='"')quoted=!quoted;else if(c===','&&!quoted){out.push(cell);cell='';}else cell+=c;}out.push(cell);return out;};
  const head=parse(lines.shift());head[0]=head[0].replace(/^\uFEFF/,'');return lines.filter(Boolean).map(line=>Object.fromEntries(parse(line).map((v,i)=>[head[i],v])));
}
async function json(path){const r=await fetch(DATA+path);if(!r.ok)throw new Error(`${path} is missing (${r.status})`);return r.json();}
async function boundary(url){const r=await fetch(url);if(!r.ok)throw new Error('Map boundaries could not be loaded');return r.json();}
async function loadCurrentLocations(){
  if(page!=='county')return;
  const locationType=selected()?.location_type||'none';
  if(locationType==='none'){locations=[];return;}
  const cacheKey=`${measureKey}/${stateCode}/${locationType==='polygon'?countyCode:''}`;
  if(locationsCache.has(cacheKey)){locations=locationsCache.get(cacheKey);return;}
  try{
    const index=await json(`locations/${measureKey}/index.json`);
    if(locationType==='polygon'){
      const files=index[stateCode]?.[countyCode]||[];
      const parts=await Promise.all(files.map(file=>json(`locations/${measureKey}/${file}`)));
      locations={type:'FeatureCollection',features:parts.flatMap(part=>part.features||[])};
    }else{
      const files=index[stateCode]||[];
      const parts=await Promise.all(files.map(file=>json(`locations/${measureKey}/${file}`)));
      locations=parts.flat();
    }
  }catch{locations=locationType==='polygon'?{type:'FeatureCollection',features:[]}:[];}
  locationsCache.set(cacheKey,locations);
}
function selected(){return choices.find(x=>x.measure_key===measureKey)||null;}
function renderMeasureInfo(){const choice=selected(),description=$('description-info'),provenance=$('provenance-info');if(!description||!provenance)return;description.replaceChildren();provenance.replaceChildren();const add=(parent,title,body)=>{const heading=document.createElement('h2');heading.textContent=title;const p=document.createElement('p');p.textContent=body||'Select a measure to view its information.';parent.append(heading,p);};add(description,choice?.measure_label||'Description',choice?.description||'Select a measure to view its description.');if(choice?.nass_disclaimer){const note=document.createElement('p');note.className='source-attribution';note.textContent='This product uses the NASS API but is not endorsed or certified by NASS.';description.append(note);}add(provenance,'Provenance',choice?.provenance||'Select a measure to view its provenance.');}
function setupInfoTabs(){const buttons=[...document.querySelectorAll('[data-info-tab]')],panels={description:$('description-info'),provenance:$('provenance-info')};buttons.forEach(button=>button.addEventListener('click',()=>{const panel=panels[button.dataset.infoTab],wasOpen=!panel.hidden;Object.values(panels).forEach(p=>{p.classList.remove('is-open');p.hidden=true;});buttons.forEach(b=>b.setAttribute('aria-pressed','false'));if(!wasOpen){panel.hidden=false;requestAnimationFrame(()=>panel.classList.add('is-open'));button.setAttribute('aria-pressed','true');}}));}
function metricValue(rows, geo, measure=measureKey){const row=rows.find(x=>x.measure_id===measure&&x.geo_id===geo);return row?Number(row.value):0;}
function currentRows(rows){
  if(selectedYear===null)return rows;
  const source=page==='national'?stateYears:countyYears;
  const yearly=source.filter(r=>r.measure_id===measureKey&&Number(r.year)===selectedYear).map(r=>({measure_id:r.measure_id,geo_id:r.geo_id,value:r.value}));
  return yearly.length?yearly:rows;
}
function rowsForMap(){return page==='national'?currentRows(states):page==='state'?currentRows(counties):[];}
function countFor(geo){return metricValue(rowsForMap(),geo);}
function color(v,max){if(v<=0)return '#dfe5e2';const t=Math.max(0,Math.min(1,v/(max||1)));const stops=['#a1d2a5','#7cba80','#4c873f','#122906'];const p=t*(stops.length-1),i=Math.min(stops.length-2,Math.floor(p)),f=p-i;const hex=(n)=>parseInt(n,16);const rgb=[1,3,5].map(k=>Math.round(hex(stops[i].slice(k,k+2))*(1-f)+hex(stops[i+1].slice(k,k+2))*f));return `rgb(${rgb.join(',')})`;}
function colorScale(values){const positive=values.filter(v=>Number.isFinite(v)&&v>0).sort((a,b)=>a-b);if(!positive.length)return 1;return positive[Math.max(0,Math.ceil(positive.length*.9)-1)];}
function displayValue(v){return Number.isFinite(v)?number.format(v):'0';}
function compactValue(v){if(!Number.isFinite(v))return '0';const amount=Math.abs(v),unit=amount>=1e9?1e9:amount>=1e6?1e6:amount>=1e3?1e3:1,suffix=unit===1e9?'b':unit===1e6?'m':unit===1e3?'k':'';return `${v<0?'-':''}${number.format(amount/unit)}${suffix}`;}
function parseState(feature){const p=feature.properties||{};if(p.STATEFP)return String(p.STATEFP).padStart(2,'0');if(p.STATE)return String(p.STATE).padStart(2,'0');if(p.name)return stateByName[String(p.name).toLowerCase()];return String(feature.id||'').slice(0,2);}
function parseCounty(feature){const p=feature.properties||{};return String(feature.id||p.GEO_ID||p.GEOID||'').replace(/^\D+/, '').padStart(5,'0').slice(-5);}
function addTooltip(layer,label,value){layer.bindTooltip(`${label}<br><strong>${displayValue(value)}</strong>`,{sticky:true});}
function showMessage(message){$('legend').textContent=message;}
function initMap(){
  map=L.map('map',{scrollWheelZoom:false,preferCanvas:true}).setView([38,-96],4);
  if(page==='county')L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:18,attribution:'© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
  locationLayer=L.layerGroup().addTo(map);
}
async function renderNational(){
  if(!window.d3)throw new Error('The D3 map library did not load');
  const [data,outline]=await Promise.all([boundaries?Promise.resolve(boundaries):json('boundaries.json'),stateOutline?Promise.resolve(stateOutline):json('us-states.json')]);
  boundaries=data;stateOutline=outline;
  const mapElement=$('map'),width=Math.max(320,mapElement.clientWidth),height=Math.max(360,mapElement.clientHeight),insetHeight=Math.min(142,Math.max(104,height*.18));
  const features=outline.features||[],values=features.map(f=>countFor(parseState(f))),max=colorScale(values);
  const projection=d3.geoAlbersUsa().fitExtent([[12,12],[width-12,height-insetHeight-10]],{type:'FeatureCollection',features});
  const path=d3.geoPath().projection(projection);
  const svg=d3.select(mapElement).selectAll('svg').data([null]);
  svg.exit().remove();
  const root=svg.enter().append('svg').merge(svg).attr('width','100%').attr('height','100%').attr('viewBox',`0 0 ${width} ${height}`).attr('preserveAspectRatio','xMidYMid meet').attr('role','img').attr('aria-label','United States state map');
  root.selectAll('*').remove();
  const statePaths=root.append('g').selectAll('path').data(features).enter().append('path')
    .attr('d',path).attr('fill',f=>color(countFor(parseState(f)),max)).attr('fill-opacity',.96)
    .attr('stroke','#fff').attr('stroke-width',1).style('cursor','pointer')
    .on('click',f=>go('state.html',{state:parseState(f)}));
  statePaths.append('title').text(f=>`${stateNames[parseState(f)]||'State'}: ${displayValue(countFor(parseState(f)))}`);

  const insetCodes=['60','66','69','72','78'];
  const territoryFeatures=(data.states.features||[]).filter(f=>insetCodes.includes(parseState(f))).sort((a,b)=>insetCodes.indexOf(parseState(a))-insetCodes.indexOf(parseState(b)));
  const gap=8,startX=width*.56,boxW=(width-startX-12-gap*4)/5,boxY=height-insetHeight+8,boxH=insetHeight-24;
  territoryFeatures.forEach((feature,index)=>{
    const code=parseState(feature),x=startX+index*(boxW+gap),y=boxY;
    const localProjection=d3.geoMercator().fitExtent([[x+5,y+4],[x+boxW-5,y+boxH-15]],feature);
    const localPath=d3.geoPath().projection(localProjection),group=root.append('g');
    group.append('rect').attr('x',x).attr('y',y).attr('width',boxW).attr('height',boxH).attr('fill','none').attr('stroke','#fff').attr('stroke-width',1.2);
    group.append('path').datum(feature).attr('d',localPath).attr('fill',color(countFor(code),max)).attr('fill-opacity',.96).attr('stroke','#fff').attr('stroke-width',1).style('cursor','pointer').on('click',()=>go('state.html',{state:code}));
    group.append('text').attr('x',x+boxW/2).attr('y',y+boxH-4).attr('text-anchor','middle').attr('font-size',10).attr('fill','#3d5544').text(({60:'AS',66:'GU',69:'MP',72:'PR',78:'VI'})[code]);
    group.append('title').text(stateNames[code]||'Territory');
  });
  showLegend(max,'90th percentile · click a state to view its counties');
}
async function renderState(){
  const data=boundaries||await json('boundaries.json');boundaries=data;
  const all=data.counties.features||[], features=all.filter(f=>parseCounty(f).startsWith(stateCode));
  const values=features.map(f=>countFor(parseCounty(f))),max=colorScale(values);
  $('page-title').textContent=`${stateNames[stateCode]||'State'} by county`;
  const el=$('map'),width=Math.max(320,el.clientWidth),height=Math.max(300,el.clientHeight),collection={type:'FeatureCollection',features};
  const projection=d3.geoAlbers().fitExtent([[6,6],[width-6,height-6]],collection),path=d3.geoPath().projection(projection);
  const svg=d3.select(el).selectAll('svg').data([null]);svg.exit().remove();
  const root=svg.enter().append('svg').merge(svg).attr('width','100%').attr('height','100%').attr('viewBox',`0 0 ${width} ${height}`).attr('preserveAspectRatio','xMidYMid meet').attr('role','img').attr('aria-label',`${stateNames[stateCode]||'State'} counties`);
  root.selectAll('*').remove();root.append('g').selectAll('path').data(features).enter().append('path').attr('d',path).attr('fill',f=>color(countFor(parseCounty(f)),max)).attr('fill-opacity',.95).attr('stroke','#fff').attr('stroke-width',.8).style('cursor','pointer').on('click',f=>go('county.html',{county:parseCounty(f)})).append('title').text(f=>{const id=parseCounty(f);return `${(f.properties||{}).NAME||`County ${id.slice(-3)}`}: ${displayValue(countFor(id))}`;});
  showLegend(max,'');
}
async function renderCounty(){
  const data=boundaries||await json('boundaries.json');boundaries=data;
  const feature=(data.counties.features||[]).find(f=>parseCounty(f)===countyCode);
  shapeLayer?.remove();
  if(feature){shapeLayer=L.geoJSON(feature,{style:{color:'#284a2a',weight:3,fillColor:'#7cba80',fillOpacity:.18}}).addTo(map);map.fitBounds(shapeLayer.getBounds(),{padding:[22,22]});const p=feature.properties||{};$('page-title').textContent=`${p.NAME||'County'}, ${stateNames[stateCode]||''}`.replace(', ',' · ');}
  locationLayer.clearLayers();
  const polygonLocations=selected()?.location_type==='polygon';
  if(polygonLocations){
    const features=(locations.features||[]).filter(x=>x.properties?.county_fips===countyCode&&x.properties?.state_fips===stateCode);
    L.geoJSON({type:'FeatureCollection',features},{style:{color:'#18370d',weight:1,fillColor:'#4c873f',fillOpacity:.58},onEachFeature:(feature,layer)=>{const p=feature.properties||{};layer.bindPopup(`<strong>${escapeHtml(p.name||'Forest Service land')}</strong><br>${escapeHtml(p.land_unit_type||'')}<br>${displayValue(Number(p.acres)||0)} acres`);}}).addTo(locationLayer);
  }else{
    const pointRows=locations.filter(x=>x.county===countyCode&&x.state===stateCode&&(selectedYear===null||!Array.isArray(x.years)||x.years.includes(selectedYear)));
    pointRows.forEach(x=>{const marker=L.circleMarker([x.lat,x.lon],{radius:5,weight:1.5,color:'#fff',fillColor:'#18370d',fillOpacity:.9}).addTo(locationLayer);marker.bindPopup(`<strong>${escapeHtml(x.name)}</strong><br>${displayValue(Number(x.value)||1)}`);});
  }
  showMessage(polygonLocations?'Land polygons · select a polygon for its unit and acreage':'');
}
function escapeHtml(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function showLegend(max,help){$('legend').innerHTML='';}
function go(file,extra={}){const q=new URLSearchParams({measure:measureKey,state:stateCode,...extra});location.href=`${file}?${q.toString()}`;}
function chartValues(){
  const source=page==='national'?stateYears:countyYears;
  const key=page==='national'?null:page==='state'?stateCode:countyCode;
  const vals=new Map();for(const r of source){const year=Number(r.year);if(r.measure_id!==measureKey)continue;if(key&&!(page==='state'?r.geo_id.startsWith(key):r.geo_id===key))continue;vals.set(year,(vals.get(year)||0)+Number(r.value));}
  return [...vals].sort((a,b)=>a[0]-b[0]);
}
function renderChart(){
  const canvas=$('year-chart'),empty=$('chart-empty'),control=$('year-control'),data=chartValues();
  if(!measureKey){clearChart(canvas);canvas.hidden=true;empty.hidden=true;control.innerHTML='';selectedYear=null;return;}
  if(!data.length){clearChart(canvas);canvas.hidden=true;empty.hidden=false;empty.textContent='No yearly values are available for this measure.';control.innerHTML='';selectedYear=null;return;}
  canvas.hidden=false;empty.hidden=true;if(selectedYear!==null&&!data.some(x=>x[0]===selectedYear))selectedYear=null;
  const [min,max]=[data[0][0],data[data.length-1][0]];
  const finalLabel=selected()?.aggregation_type==='slowly_changing'?'Final':'Total';
  control.innerHTML=`<button type="button" id="total-year" aria-label="Show ${finalLabel.toLowerCase()} measure">${finalLabel}</button><button type="button" id="play-years" aria-label="Animate years">▶ Play</button><input id="year-range" type="range" min="0" max="${data.length-1}" value="${Math.max(0,data.findIndex(x=>x[0]===selectedYear))}" aria-label="Select year"><span class="year-current">${selectedYear??finalLabel}</span>`;
  const selectYear=year=>{stopPlayback();selectedYear=year;syncYearControl(data);renderChartBars(data);renderMap();};
  $('year-range').addEventListener('input',e=>selectYear(data[Number(e.target.value)][0]));
  $('total-year').addEventListener('click',()=>selectYear(null));
  $('play-years').addEventListener('click',e=>{if(playTimer){stopPlayback();return;}let i=selectedYear===null?-1:data.findIndex(x=>x[0]===selectedYear);e.target.textContent='■ Stop';playTimer=setInterval(()=>{i=(i+1)%data.length;selectedYear=data[i][0];syncYearControl(data);renderChartBars(data);renderMap();},850);});
  canvas.onclick=event=>{const rect=canvas.getBoundingClientRect(),x=event.clientX-rect.left,p={l:66,r:10},step=(rect.width-p.l-p.r)/data.length,index=Math.floor((x-p.l)/step);if(index>=0&&index<data.length)selectYear(data[index][0]);};
  canvas.onmousemove=event=>{const rect=canvas.getBoundingClientRect(),x=event.clientX-rect.left,p={l:66,r:10},step=(rect.width-p.l-p.r)/data.length,index=Math.floor((x-p.l)/step);if(index<0||index>=data.length||x<p.l||x>rect.width-p.r){canvas.title='';canvas.style.cursor='default';return;}const [year,value]=data[index];canvas.title=`${year}: ${compactValue(value)} (${displayValue(value)})`;canvas.style.cursor='pointer';};
  canvas.onmouseleave=()=>{canvas.title='';canvas.style.cursor='pointer';};
  renderChartBars(data);
}
function clearChart(canvas){const ctx=canvas.getContext('2d');ctx.setTransform(1,0,0,1,0,0);ctx.clearRect(0,0,canvas.width,canvas.height);}
function stopPlayback(){if(playTimer){clearInterval(playTimer);playTimer=null;}const button=$('play-years');if(button)button.textContent='▶ Play';}
function syncYearControl(data){const range=$('year-range');if(range)range.value=selectedYear===null?0:data.findIndex(x=>x[0]===selectedYear);const label=document.querySelector('.year-current');if(label)label.textContent=selectedYear??(selected()?.aggregation_type==='slowly_changing'?'Final':'Total');}
function renderChartBars(data){
  const canvas=$('year-chart'),ctx=canvas.getContext('2d'),rect=canvas.getBoundingClientRect(),ratio=window.devicePixelRatio||1,h=canvas.clientHeight||130;canvas.width=Math.round(rect.width*ratio);canvas.height=Math.round(h*ratio);ctx.scale(ratio,ratio);const w=rect.width,p={l:66,r:10,t:9,b:28},max=Math.max(...data.map(x=>x[1]),1),plotW=w-p.l-p.r,plotH=h-p.t-p.b;
  ctx.clearRect(0,0,w,h);ctx.strokeStyle='#78867e';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(p.l,p.t);ctx.lineTo(p.l,h-p.b);ctx.lineTo(w-p.r,h-p.b);ctx.stroke();ctx.font='10px Arial';ctx.fillStyle='#334239';ctx.textAlign='right';ctx.fillText(compactValue(max),p.l-6,p.t+5);ctx.fillText('0',p.l-6,h-p.b+3);
  const step=plotW/data.length,bw=1.3*Math.max(4,Math.min(36,step*.62));data.forEach(([year,value],i)=>{const bh=value/max*(plotH-4),x=p.l+i*step+(step-bw)/2,y=h-p.b-bh;ctx.fillStyle=Number(year)===selectedYear?'#122906':'#315d24';ctx.fillRect(x,y,bw,bh);ctx.textAlign='center';ctx.fillStyle='#28382d';ctx.fillText(String(year),x+bw/2,h-8);});
}
async function renderMap(){if(page==='county'&&!map)return;try{if(page==='national')await renderNational();else if(page==='state')await renderState();else await renderCounty();}catch(err){showMessage(`Map unavailable: ${err.message}`);}}
function populateDropdowns(){
  const top=$('top-select'),second=$('second-select'),measure=$('measure-select');
  const set=(select,values,value,placeholder,disabled=false)=>{const blank=document.createElement('option');blank.value='';blank.textContent=placeholder;select.replaceChildren(blank,...values.map(v=>{const o=document.createElement('option');o.value=v;o.textContent=v;return o;}));select.value=values.includes(value)?value:'';select.disabled=disabled;};
  const tops=[...new Set(choices.map(x=>x.top_level))],current=selected();set(top,tops,current?.top_level||'','Select an owner');
  const updateMeasures=()=>{const items=choices.filter(x=>x.top_level===top.value&&x.second_level===second.value);const selectedChoice=items.find(x=>x.measure_key===measureKey);set(measure,items.map(x=>x.measure_label),selectedChoice?.measure_label||'','Select a measure',!second.value);};
  const updateSecond=()=>{const seconds=[...new Set(choices.filter(x=>x.top_level===top.value).map(x=>x.second_level))];const selectedChoice=choices.find(x=>x.measure_key===measureKey&&x.top_level===top.value);set(second,seconds,selectedChoice?.second_level||'','Select a source',!top.value);updateMeasures();};
  updateSecond();top.addEventListener('change',()=>{measureKey='';updateSecond();changeMeasure();});second.addEventListener('change',()=>{measureKey='';updateMeasures();changeMeasure();});measure.addEventListener('change',()=>{measureKey=choices.find(x=>x.measure_label===measure.value&&x.top_level===top.value&&x.second_level===second.value)?.measure_key||'';changeMeasure();});
}
function changeMeasureInfo(){renderMeasureInfo();}
async function changeMeasure(){selectedYear=null;stopPlayback();renderMeasureInfo();updateNav();renderChart();if($('selected-summary'))$('selected-summary').textContent=selected()?.measure_label||'';if(!measureKey){if(window.d3)d3.select('#map').selectAll('svg').remove();if(map)map.remove();map=null;shapeLayer=null;locationLayer=null;locations=[];showMessage('Choose a measure to populate the map.');return;}if(!countyCode){const first=counties.find(x=>x.measure_id===measureKey&&x.geo_id.startsWith(stateCode));countyCode=first?.geo_id||'';}await loadCurrentLocations();if(page==='county'&&!map)initMap();await renderMap();}
function updateNav(){document.querySelectorAll('nav a').forEach(a=>{const q=new URLSearchParams({measure:measureKey,state:stateCode});if(countyCode)q.set('county',countyCode);a.href=`${a.getAttribute('href').split('?')[0]}?${q.toString()}`;});const allStates=document.querySelector('.back-link[href^="index.html"]');if(allStates)allStates.href=`index.html?measure=${encodeURIComponent(measureKey)}`;if($('back-state'))$('back-state').href=`state.html?measure=${encodeURIComponent(measureKey)}&state=${encodeURIComponent(stateCode)}`;}
async function start(){
  try{
    const [csv, s, c, sy, cy]=await Promise.all([fetch('measure_options.csv').then(r=>r.text()),json('states.json'),json('counties.json'),json('state_years.json'),json('county_years.json')]);
    choices=csvRows(csv);states=s;counties=c;stateYears=sy;countyYears=cy;
    if(!choices.some(x=>x.measure_key===measureKey))measureKey='';
    if(measureKey&&!countyCode){const first=counties.find(x=>x.measure_id===measureKey&&x.geo_id.startsWith(stateCode));countyCode=first?.geo_id||'';}
    populateDropdowns();setupInfoTabs();renderMeasureInfo();updateNav();
    renderChart();
    if(measureKey){await loadCurrentLocations();if(page==='county')initMap();await renderMap();}
    else showMessage('Choose a measure to populate the map.');
    if($('selected-summary'))$('selected-summary').textContent=selected()?.measure_label||'';
  }catch(err){document.querySelector('.visual-column').innerHTML=`<section class="map-panel"><h1>Web data is not built yet</h1><p class="empty-hint">Run <code>python build_web_data.py</code> after the pipeline outputs are available. ${escapeHtml(err.message)}</p></section>`;}
}
window.addEventListener('resize',()=>{if(map)map.invalidateSize();if((page==='national'||page==='state')&&measureKey)renderMap();if(!$('year-chart').hidden)renderChart();});
start();
