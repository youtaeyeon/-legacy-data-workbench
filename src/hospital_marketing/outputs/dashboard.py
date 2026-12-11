from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from ..domain import ContentScript, Hospital, PublicMaterial
from ..public_content import (
    requires_timestamp_evidence,
    verified_claims,
    verified_equipment_usage,
    verified_evidence_entries,
)
from ..repository import Repository
from ..report import ImportReport
from ..version import APP_VERSION


def _safe_url(value: str) -> str | None:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or any(char in value for char in "\r\n\t"):
        return None
    return value.strip()


def _temporal(value) -> str:
    return value.isoformat() if value is not None else ""


def _public_material_record(item: PublicMaterial) -> dict:
    require_timestamp = requires_timestamp_evidence(item.is_video, item.analysis_scope)
    verified_fields = {
        field_name: verified_claims(
            values,
            field_name,
            item.evidence,
            require_timestamp=require_timestamp,
        )
        for field_name, values in (
            ("treatments", item.treatments),
            ("equipment_introduced", item.equipment_introduced),
            ("care_methods", item.care_methods),
            ("consultation_methods", item.consultation_methods),
            ("reservation_methods", item.reservation_methods),
            ("topics", item.topics),
        )
    }
    verified_usage = verified_equipment_usage(
        item.equipment_usage,
        item.evidence,
        require_timestamp=require_timestamp,
    )
    verified_evidence = verified_evidence_entries(
        item.evidence,
        {**verified_fields, "equipment_usage": verified_usage},
        require_timestamp=require_timestamp,
    )

    def evidence_record(evidence) -> dict:
        record = {
            "category": evidence.category,
            "source_url": _safe_url(evidence.source_url),
            "quote": evidence.quote,
            "start_seconds": evidence.start_seconds,
            "end_seconds": evidence.end_seconds,
        }
        if evidence.claim:
            record["claim"] = evidence.claim
        return record

    return {
        "platform": item.platform,
        "title": item.title,
        "url": _safe_url(item.url),
        "description": item.description,
        "published_at": _temporal(item.published_at),
        "checked_at": _temporal(item.checked_at),
        "channel_url": _safe_url(item.channel_url or ""),
        "collection_status": item.collection_status,
        "analysis_status": item.analysis_status,
        "analysis_scope": item.analysis_scope,
        "summary": item.summary,
        "treatments": list(verified_fields["treatments"]),
        "equipment_introduced": list(verified_fields["equipment_introduced"]),
        "equipment_usage": [
            {"equipment_name": usage.equipment_name, "usage_frequency": usage.usage_frequency, "evidence": usage.evidence}
            for usage in verified_usage
        ],
        "care_methods": list(verified_fields["care_methods"]),
        "consultation_methods": list(verified_fields["consultation_methods"]),
        "reservation_methods": list(verified_fields["reservation_methods"]),
        "topics": list(verified_fields["topics"]),
        "evidence": [
            evidence_record(evidence)
            for evidence in verified_evidence
            if _safe_url(evidence.source_url)
        ],
        "analysis_error": item.analysis_error,
    }


def _record(repository: Repository, hospital: Hospital, scripts: dict[str, ContentScript]) -> dict:
    deliveries = repository.list_deliveries(hospital.hospital_id)
    materials = repository.list_materials(hospital.hospital_id)
    channels = repository.list_channels(hospital.hospital_id)
    candidates = repository.list_channel_candidates(hospital.hospital_id, "pending")
    contents = repository.list_contents(hospital.hospital_id)
    public_materials = repository.list_public_materials(hospital.hospital_id)
    collection_statuses = repository.list_public_collection_status(hospital.hospital_id)
    scripts_for_hospital = [scripts[item.url] for item in contents if item.url in scripts]
    return {
        "hospital_id": hospital.hospital_id,
        "hospital_name": hospital.hospital_name,
        "region": hospital.region or "",
        "address": hospital.address or "",
        "contract_date": hospital.contract_date.isoformat() if hospital.contract_date else "",
        "contract_status": "거래 병원" if hospital.contract_date else "거래 정보 없음",
        "summary": repository.get_hospital_summary(hospital.hospital_id) or "",
        "planning_memo": "",
        "review_status": "not_started",
        "excluded_channels": [],
        "products": sorted({item.product_name for item in deliveries}),
        "deliveries": [
            {"product_name": item.product_name, "delivery_date": item.delivery_date.isoformat() if item.delivery_date else "", "quantity": item.quantity}
            for item in deliveries
        ],
        "materials": [
            {"product_name": item.product_name, "material_name": item.material_name, "quantity": item.quantity, "status": item.status}
            for item in materials
        ],
        "channels": [
            {"platform": item.platform, "channel_name": item.channel_name, "url": _safe_url(item.url), "status": "자동 수집"}
            for item in channels if _safe_url(item.url)
        ],
        "pending_channels": [
            {"platform": item["platform"], "channel_name": item["channel_name"], "url": _safe_url(item["url"]), "status": "확인 필요"}
            for item in candidates if _safe_url(item["url"])
        ],
        "channel_candidates": [
            {"platform": item["platform"], "channel_name": item["channel_name"], "url": _safe_url(item["url"]), "confidence": item["confidence"]}
            for item in candidates if _safe_url(item["url"])
        ],
        "briefing": next((item.summary for item in scripts_for_hospital if item.summary), ""),
        "contents": [
            {"platform": item.platform, "title": item.title, "url": _safe_url(item.url), "matched_product": item.matched_product or "", "published_at": item.published_at.isoformat() if item.published_at else "", "evidence": item.evidence or "", "relevance_status": item.relevance_status, "script_text": scripts[item.url].script_text if item.url in scripts else "", "script_summary": scripts[item.url].summary if item.url in scripts else "", "usage_status": scripts[item.url].usage_status if item.url in scripts else "미활용", "has_script": bool(scripts.get(item.url) and scripts[item.url].script_text)}
            for item in contents if _safe_url(item.url)
        ],
        "public_materials": [
            _public_material_record(item)
            for item in public_materials if _safe_url(item.url)
        ],
        "public_collection_status": [
            {
                "platform": row["platform"],
                "status": row["status"],
                "reason": row["reason"],
                "checked_at": row["checked_at"],
            }
            for row in collection_statuses
        ],
    }


def _dashboard_html(payload: str) -> str:
    template = '''<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="generator" content="hospital-marketing __APP_VERSION__"><title>병원 마케팅 대시보드</title><style>
:root{--blue:#7899f5;--green:#78b96d;--orange:#e5a43d;--ink:#34354b;--muted:#77788b;--line:#e8e7ef;--glass:#ffffffc9}
*{box-sizing:border-box}body{margin:0;color:var(--ink);font:15px/1.55 "Noto Sans KR","Malgun Gothic",sans-serif;background:linear-gradient(135deg,#e9e7fb,#f4f0f8 55%,#e8eff7);min-height:100vh}
.side{position:fixed;inset:0 auto 0 0;width:218px;padding:24px 14px;background:#ffffff99;backdrop-filter:blur(18px);border-right:1px solid #fff;z-index:2}.brand{font-size:18px;font-weight:800;line-height:1.35;word-break:keep-all;padding:8px 10px 24px}.side-link{display:block;width:100%;text-align:left;border:0;background:transparent;color:var(--ink);padding:11px 13px;border-radius:12px;margin:4px 0;font:inherit;cursor:pointer}.side-link:hover,.side-link.on{background:#7899f522;color:#466bd0}.shell{margin-left:218px;padding:25px;max-width:1600px}.crumb{color:var(--muted);font-size:13px;margin:0 0 14px}.layout{display:grid;grid-template-columns:minmax(0,1fr) 270px;gap:20px}.glass{background:var(--glass);backdrop-filter:blur(18px);border:1px solid #ffffffd9;border-radius:19px;box-shadow:0 10px 35px #4c4b6c12;padding:20px;margin-bottom:16px}h1{font-size:29px;margin:0}h2{font-size:19px;margin:0 0 14px}h3{font-size:16px;margin:18px 0 9px}.sub{color:var(--muted)}.topline{display:flex;justify-content:space-between;gap:16px;align-items:center;margin-bottom:18px}.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.kpi{background:#fff9;border-radius:15px;padding:15px}.kpi b{display:block;font-size:25px}.tag{display:inline-block;padding:3px 10px;border-radius:20px;background:#7899f522;color:#466bd0;font-size:12px;margin:2px}.tag.green{background:#78b96d24;color:#43873a}.tag.orange{background:#e5a43d25;color:#a66d13}.tools{display:flex;gap:9px;flex-wrap:wrap;margin:12px 0}.tools input,.tools select{border:1px solid var(--line);border-radius:10px;background:#fff;padding:10px;font:inherit}.tools input{flex:1;min-width:180px}.hospital-list{display:grid;gap:9px}.hospital-row{border:1px solid var(--line);border-radius:13px;padding:13px;background:#fff9;display:flex;justify-content:space-between;align-items:center;gap:12px;cursor:pointer}.hospital-row:hover{border-color:var(--blue)}.two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.info-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.info{background:#fff9;padding:12px;border-radius:12px;overflow-wrap:anywhere}.info small{display:block;color:var(--muted)}.tabs{display:flex;gap:6px;overflow:auto;border-bottom:1px solid var(--line);margin:14px 0}.tab{white-space:nowrap;border:0;background:none;padding:10px 12px;color:var(--muted);font:inherit;cursor:pointer}.tab.on{color:#466bd0;border-bottom:2px solid var(--blue)}.channel{padding:12px;border:1px solid var(--line);border-radius:13px;background:#fff9}.channel a,.item a{color:#466bd0;overflow-wrap:anywhere}.item{padding:12px 2px;border-bottom:1px solid var(--line)}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600}.rail-state{padding:10px 0;border-bottom:1px solid var(--line)}.empty{color:var(--muted);padding:18px;text-align:center}.empty-state{margin-top:16px;padding:24px;border:1px dashed var(--line);border-radius:16px;background:#fff9;text-align:center}.empty-state h2{margin:0 0 8px;font-size:18px}.empty-state p{margin:0;color:var(--muted)}.gallery{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.gallery-item{border:1px solid var(--line);border-radius:14px;padding:14px;background:#fff9}.btn{border:0;background:var(--blue);color:white;border-radius:10px;padding:9px 14px;cursor:pointer}.script-modal{position:fixed;inset:0;background:#0007;backdrop-filter:blur(5px);display:grid;place-items:center;padding:20px;z-index:4;opacity:1;transition:opacity .2s ease}.script-dialog{background:white;border-radius:18px;padding:24px;max-width:700px;width:100%;max-height:85vh;overflow:auto;transform:scale(1);transition:transform .2s ease}.script-modal.modal-opening{animation:modal-fade-in .2s ease both}.script-modal.modal-opening .script-dialog{animation:dialog-pop-in .2s ease both}.script-modal.modal-closing{opacity:0}.script-modal.modal-closing .script-dialog{transform:scale(.96)}.tab-underline{position:absolute;bottom:-1px;left:0;height:2px;width:0;background:var(--blue);transform:translateX(0);transition:transform .22s ease,width .22s ease;pointer-events:none}.tabs{position:relative}.tab{border-bottom:2px solid transparent}.hospital-row,.channel,.gallery-item,.btn{transition:transform .16s ease,box-shadow .16s ease,border-color .16s ease}.hospital-row:hover,.channel:hover,.gallery-item:hover,.btn:hover{transform:translateY(-2px);box-shadow:0 8px 20px #34354b20}.hospital-row:active,.channel:active,.gallery-item:active,.btn:active{transform:translateY(0) scale(.985)}.hospital-row:not(.hospital-head),.gallery-item,.channel{animation:list-appear .28s ease both}.view-leave{animation:screen-leave .12s ease both}.view-enter{animation:screen-enter .24s ease both}.view-enter.view-reverse{animation-name:screen-enter-reverse}.tab-panel-enter{animation:tab-appear .18s ease both}.script-dialog[hidden],.script-modal[hidden],[hidden]{display:none!important}.script-body{white-space:pre-wrap}.copyright{font-size:13px;color:var(--muted)}
::view-transition-old(root){animation:screen-fade-out .15s ease both}::view-transition-new(root){animation:screen-enter .25s ease both}html.reverse-view-transition::view-transition-new(root){animation-name:screen-enter-reverse}::view-transition-old(hospital-shared),::view-transition-new(hospital-shared){animation-duration:.25s}@keyframes screen-fade-out{to{opacity:0}}@keyframes screen-leave{to{opacity:0;transform:translateY(-5px)}}@keyframes screen-enter{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:translateY(0)}}@keyframes screen-enter-reverse{from{opacity:0;transform:translateY(-10px)}to{opacity:1;transform:translateY(0)}}@keyframes dialog-pop-in{from{transform:scale(.96)}to{transform:scale(1)}}@keyframes tab-appear{from{opacity:0}to{opacity:1}}@keyframes list-appear{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:translateY(0)}}@keyframes modal-fade-in{from{opacity:0}to{opacity:1}}@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;scroll-behavior:auto!important;transition-duration:.01ms!important}}
@media(max-width:1100px){.layout{grid-template-columns:1fr}.rail{order:2}}@media(max-width:700px){.side{display:none}.shell{margin:0;padding:14px}.info-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.kpis{grid-template-columns:1fr}.two,.gallery{grid-template-columns:1fr}h1{font-size:23px}}
</style><style>#hospital-management .hospital-row:not(.hospital-head){display:grid;grid-template-columns:2fr 1fr 1fr .7fr .7fr}#hospital-management .hospital-head{font-weight:700;background:#7899f511;cursor:default}@media(max-width:800px){#hospital-management .hospital-row{grid-template-columns:1.5fr 1fr 1fr .7fr .7fr;font-size:12px;padding:9px}}</style></head><body>
<nav class="side" aria-label="주요 메뉴"><div class="brand">병원 마케팅<br>대시보드</div>
<button class="side-link on" data-view="dashboard">대시보드</button><button class="side-link" data-view="hospitals">병원 관리</button><button class="side-link" data-view="channels">SNS 채널</button><button class="side-link" data-view="collected">수집 콘텐츠</button><button class="side-link" data-view="analysis">AI 분석</button><button class="side-link" data-view="creation">콘텐츠 제작</button></nav>
<main class="shell"><p class="crumb" id="breadcrumb">홈　/　대시보드</p><p class="sub">MOCK DATA · MARKETING WIKI</p><section class="layout"><div>
<section class="glass" id="dashboard-summary"><div id="overview"><div class="topline"><div><h1>대시보드</h1><div class="sub">전체 병원과 이번 가져오기 요약을 확인합니다.</div></div></div><div id="kpis" class="kpis"></div></div><section class="empty-state" id="empty-dashboard-state" hidden><h2>저장된 병원 조사 데이터가 없습니다</h2><p>현재 데이터베이스에 저장된 실제 조사 자료가 없습니다. 메인 화면의 공식 홈페이지·SNS 탐색에서 병원을 등록하거나 원본 파일을 가져오면 이 화면에 표시됩니다.</p></section><div class="two"><section><h2>이번 가져오기</h2><div id="import-summary"></div></section><section><h2>채널 확인 필요</h2><div id="channel-review"></div></section></div></section>
<section class="glass" id="hospital-management" hidden><div id="hospital-list"><h1>병원 관리</h1><div class="tools"><input id="search-filter" type="search" placeholder="병원명·지역·제품·콘텐츠 검색" aria-label="병원 검색"><select id="product-filter" aria-label="제품 필터"><option value="">전체 제품</option></select><select id="platform-filter" aria-label="채널 필터"><option value="">전체 채널</option></select></div><div id="hospitals" class="hospital-list"></div></div></section>
<section class="glass" id="hospital-detail" hidden><div class="topline"><div><h1 id="detail-name"></h1><div id="detail-address" class="sub"></div></div><button class="btn" id="back-list" type="button">병원 목록</button></div><div id="detail-tags"></div><h2>병원 기본정보</h2><div id="basic-info" class="info-grid"></div><div id="hospital-tabs" class="tabs" role="tablist"><button class="tab on" data-tab="summary">전체 요약</button><button class="tab" data-tab="channels">SNS 채널</button><button class="tab" data-tab="collected">수집 콘텐츠</button><button class="tab" data-tab="analysis">AI 분석</button><button class="tab" data-tab="materials">제작 자료</button><span class="tab-underline" aria-hidden="true"></span></div><div id="tab-panel"></div></section>
<section class="glass" id="global-panel" hidden></section></div>
<aside class="rail" id="right-rail"><section class="glass"><h2>확인 및 업무 상태</h2><div id="timeline"></div></section><section class="glass"><h2>AI 병원 브리핑</h2><p id="briefing" class="sub">병원에서 수집된 콘텐츠 요약이 없습니다.</p></section></aside></section>
<p class="copyright">병원 영상·글은 병원의 저작물이므로 SNS 활용 시 사전 허락과 출처 표기가 필요합니다. 스크립트는 소재 발굴·참고용입니다.</p></main>
<div class="script-modal" id="script-modal" hidden><section class="script-dialog" role="dialog" aria-modal="true" aria-labelledby="script-title"><button class="btn" id="script-close" type="button">닫기</button><h2 id="script-title"></h2><p id="script-meta" class="sub"></p><p id="script-status"></p><h3>스크립트</h3><div id="script-text" class="script-body"></div><h3>요약 · 콘텐츠 소재</h3><div id="script-summary" class="script-body"></div><button class="btn" id="script-copy" type="button">스크립트 복사</button><p><a id="script-source-link" target="_blank" rel="noopener noreferrer">원문에서 보기</a></p></section></div>
<script src="data.js"></script><script>
(()=>{const dashboardData=window.__DASHBOARD_DATA__,data=dashboardData.hospitals,registeredProducts=dashboardData.product_keywords;let selected=null,tab='summary',view='dashboard',transitionTimer=null,modalTimer=null,currentViewTransition=null;const reduceMotion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;const $=id=>document.getElementById(id),el=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n},transitionTo=(update,sharedElement,reverse=false)=>{if(reduceMotion){update();return}if(currentViewTransition){currentViewTransition.skipTransition();currentViewTransition=null}if(sharedElement){sharedElement.style.setProperty('view-transition-name','hospital-shared');$('hospital-detail').style.setProperty('view-transition-name','hospital-shared')}if(document.startViewTransition){document.documentElement.classList.toggle('reverse-view-transition',reverse);const transition=document.startViewTransition(update);currentViewTransition=transition;transition.finished.finally(()=>{if(currentViewTransition===transition){document.documentElement.classList.remove('reverse-view-transition');if(sharedElement){sharedElement.style.viewTransitionName='';$('hospital-detail').style.viewTransitionName=''}currentViewTransition=null}});return}clearTimeout(transitionTimer);const shell=document.querySelector('.shell');shell.classList.remove('view-enter','view-leave');shell.classList.toggle('view-reverse',reverse);void shell.offsetWidth;shell.classList.add('view-leave');transitionTimer=setTimeout(()=>{update();shell.classList.remove('view-leave');shell.classList.add('view-enter');transitionTimer=setTimeout(()=>{shell.classList.remove('view-enter','view-reverse')},260)},110)},countUp=node=>{const target=Number.parseInt(node.textContent.replace(/[^0-9-]/g,''),10);if(!Number.isFinite(target))return;if(reduceMotion){node.textContent=target.toLocaleString('ko-KR');return}const start=performance.now(),duration=600;const frame=now=>{const progress=Math.min((now-start)/duration,1);node.textContent=Math.round(target*progress).toLocaleString('ko-KR');if(progress<1)requestAnimationFrame(frame);else node.textContent=target.toLocaleString('ko-KR')};node.textContent='0';requestAnimationFrame(frame)},updateTabUnderline=()=>{const tabs=$('hospital-tabs'),active=tabs.querySelector('[data-tab].on'),underline=tabs.querySelector('.tab-underline');if(active&&underline){underline.style.width=`${active.offsetWidth}px`;underline.style.transform=`translateX(${active.offsetLeft-tabs.scrollLeft}px)`}},allChannels=h=>[...h.channels,...h.channel_candidates.map(c=>({...c,status:'확인 필요'}))],safeLink=(label,url)=>{const a=el('a','',label);if(url){try{const u=new URL(url);if(['http:','https:'].includes(u.protocol)){a.href=u.href;a.target='_blank';a.rel='noopener noreferrer'}}catch{}}return a},showDetailNow=h=>{selected=h;view='detail';tab='summary';$('dashboard-summary').hidden=true;$('hospital-management').hidden=false;$('hospital-list').hidden=true;$('overview').hidden=true;$('hospital-detail').hidden=false;$('global-panel').hidden=true;$('right-rail').hidden=false;$('detail-name').textContent=h.hospital_name;$('detail-address').textContent=h.address||h.region||'주소 정보 없음';$('detail-tags').replaceChildren(el('span','tag green',h.contract_status),el('span','tag orange',h.pending_channels.length?`SNS 확인 필요 ${h.pending_channels.length}`:'SNS 확인 완료'),el('span','tag',h.hospital_id));const fields=[['병원명',h.hospital_name],['대표자','정보 없음'],['지역',h.region||'정보 없음'],['주소',h.address||h.region||'정보 없음'],['홈페이지','정보 없음'],['거래 상태',h.contract_status]];$('basic-info').replaceChildren(...fields.map(([k,v])=>{const n=el('div','info');n.append(el('small','',k),el('b','',v));return n}));renderTab();renderRail();$('breadcrumb').textContent=`홈　/　병원 관리　/　${h.hospital_name}`},renderChannels=h=>{const list=allChannels(h);if(!list.length)return el('div','empty','등록된 채널이 없습니다.');const grid=el('div','two');for(const c of list){const card=el('div','channel');card.append(el('b','',`${c.platform} · ${c.channel_name}`),el('div',''));card.lastChild.append(safeLink(c.url||'링크 확인',c.url));card.append(el('span',`tag ${c.status==='자동 수집'?'green':'orange'}`,c.status));grid.append(card)}return grid},renderContents=h=>{const wrap=el('div');if(!h.contents.length)return el('div','empty','수집된 관련 콘텐츠가 없습니다.');const table=el('table'),head=el('tr');for(const x of ['콘텐츠','플랫폼','게시일','제품 분류','상태'])head.append(el('th','',x));table.append(head);for(const c of h.contents){const row=el('tr'),title=el('td');title.append(safeLink(c.title,c.url));row.append(title,el('td','',c.platform),el('td','',c.published_at||'날짜 미입력'),el('td','',c.matched_product||'미분류'),el('td','',c.relevance_status==='relevant'?'관련':'검토'));table.append(row)}wrap.append(table);return wrap},renderTab=()=>{document.querySelectorAll('[data-tab]').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));updateTabUnderline();const h=selected,p=$('tab-panel');p.classList.remove('tab-panel-enter');void p.offsetWidth;p.classList.add('tab-panel-enter');p.replaceChildren();if(tab==='summary'){const k=el('div','kpis');[['SNS 채널 수',allChannels(h).length],['수집 콘텐츠 수',h.contents.length],['AI 분석 결과 수',h.contents.filter(c=>c.script_summary).length]].forEach(([a,b])=>{const n=el('div','kpi');n.append(el('span','sub',a),el('b','',b));k.append(n)});p.append(k,el('h3','', '채널'));const cards=el('div','two');for(const c of allChannels(h)){const n=el('div','channel');n.append(el('b','',`${c.platform} · ${c.channel_name}`),el('div',''));n.lastChild.append(safeLink(c.url||'링크 확인',c.url));n.append(el('span',`tag ${c.status==='자동 수집'?'green':'orange'}`,c.status));cards.append(n)}p.append(cards)}else if(tab==='channels')p.append(renderChannels(h));else if(tab==='collected')p.append(renderContents(h));else if(tab==='analysis'){const brief=el('div','glass',h.briefing||'분석 요약이 없습니다.');p.append(brief,renderContents(h))}else{const cards=el('div','two');for(const m of h.materials){const n=el('div','channel');n.append(el('b','',m.material_name),el('div','sub',`${m.product_name} · ${m.quantity}개 · ${m.status}`));cards.append(n)}for(const c of h.contents.filter(x=>x.has_script)){const b=el('button','channel',`${c.title} · 스크립트 보기`);b.type='button';b.addEventListener('click',()=>openScript(h,c));cards.append(b)}p.append(cards)}p.querySelectorAll('.kpi b').forEach(countUp)},renderRail=()=>{const h=selected;if(!h){$('timeline').replaceChildren(el('div','rail-state','병원을 선택하면 업무 상태를 확인할 수 있습니다.'));$('briefing').textContent='병원에서 수집된 콘텐츠 요약이 없습니다.';return}const needs=h.pending_channels.length;$('timeline').replaceChildren(el('div','rail-state',`채널 확인 필요 · ${needs}개`),el('div','rail-state',`콘텐츠 수집 상태 · ${h.contents.length?'수집 완료':'수집 대기'}`),el('div','rail-state',`AI 분석 상태 · ${h.briefing?'분석 완료':'분석 대기'}`));$('briefing').textContent=h.briefing||'수집된 콘텐츠를 바탕으로 한 AI 요약이 아직 없습니다.'},renderList=()=>{const q=$('search-filter').value.trim().toLocaleLowerCase(),plat=$('platform-filter').value,product=$('product-filter').value,items=data.filter(h=>(!q||[h.hospital_name,h.hospital_id,h.region,h.address||'',...h.products,...h.contents.map(c=>c.title)].join(' ').toLocaleLowerCase().includes(q))&&(!plat||allChannels(h).some(c=>c.platform===plat))&&(!product||h.products.includes(product)||h.contents.some(c=>c.matched_product===product)));const header=el('div','hospital-row');header.classList.add('hospital-head');for(const label of ['병원명','지역','거래 상태','채널 수','콘텐츠 수'])header.append(el('b','',label));$('hospitals').replaceChildren(header,...items.map((h,index)=>{const row=el('div','hospital-row');row.style.animationDelay=`${Math.min(index,19)*25}ms`;row.append(el('b','',h.hospital_name),el('span','',h.region||'지역 미입력'),el('span','',h.contract_status),el('span','',String(allChannels(h).length)),el('span','',String(h.contents.length)));row.addEventListener('click',()=>showDetail(h,row));return row}));},renderDashboardKpis=()=>{const totalChannels=data.reduce((n,h)=>n+allChannels(h).length,0),totalContents=data.reduce((n,h)=>n+h.contents.length,0);$('kpis').replaceChildren(...[['전체 병원',data.length],['등록 제품',registeredProducts.length],['SNS 채널',totalChannels],['수집 콘텐츠',totalContents]].map(([a,b])=>{const n=el('div','kpi');n.append(el('span','sub',a),el('b','',b));return n}));$('kpis').querySelectorAll('.kpi b').forEach(countUp)},openScript=(h,c)=>{$('script-title').textContent=c.title;$('script-meta').textContent=`${h.hospital_name} · ${c.platform} · ${c.published_at||'날짜 미입력'}`;$('script-status').textContent=c.usage_status;$('script-text').textContent=c.script_text||'스크립트 수집 전';$('script-summary').textContent=c.script_summary||'요약·콘텐츠 소재가 없습니다.';$('script-source-link').href=c.url;const modal=$('script-modal');clearTimeout(modalTimer);modal.classList.remove('modal-closing');modal.classList.add('modal-opening');modal.hidden=false},closeScript=()=>{const modal=$('script-modal');if(reduceMotion){modal.hidden=true;modal.classList.remove('modal-opening','modal-closing');return}clearTimeout(modalTimer);modal.classList.remove('modal-opening');modal.classList.add('modal-closing');modalTimer=setTimeout(()=>{modal.hidden=true;modal.classList.remove('modal-closing')},200)},setViewNow=v=>{view=v;selected=null;$('dashboard-summary').hidden=v!=='dashboard';$('hospital-management').hidden=v!=='hospitals';$('hospital-detail').hidden=true;$('hospital-list').hidden=false;$('overview').hidden=false;$('global-panel').hidden=true;$('right-rail').hidden=false;const labels={dashboard:'대시보드',hospitals:'병원 관리',channels:'SNS 채널',collected:'수집 콘텐츠',analysis:'AI 분석',creation:'콘텐츠 제작'};$('breadcrumb').textContent=`홈　/　${labels[v]}`;document.querySelectorAll('[data-view]').forEach(b=>b.classList.toggle('on',b.dataset.view===v));if(['channels','collected','analysis','creation'].includes(v)){const panel=$('global-panel');panel.hidden=false;panel.replaceChildren(el('h2','',labels[v]));const matches=data.filter(h=>v==='channels'?allChannels(h).length:v==='collected'?h.contents.length:v==='analysis'?h.briefing||h.contents.some(c=>c.script_summary):h.contents.some(c=>c.has_script));for(const h of matches){const row=el('div','item');row.append(el('b','',h.hospital_name),el('div','sub',v==='channels'?`${allChannels(h).length} 채널`:v==='collected'?`${h.contents.length} 콘텐츠`:v==='analysis'?(h.briefing||'분석 요약 없음'):'스크립트 자료'));row.addEventListener('click',()=>showDetail(h));panel.append(row)}}renderList();if(v==='collected'){const gallery=el('div','gallery');for(const h of data)for(const c of h.contents){const card=el('article','gallery-item'),link=safeLink(c.title,c.url);card.append(link,el('div','sub',`${h.hospital_name} · ${c.platform} · ${c.published_at||'날짜 미입력'}`),el('span','tag',c.matched_product||'미분류'));gallery.append(card)}$('global-panel').append(gallery)}renderRail()};const showDetail=(h,source)=>transitionTo(()=>showDetailNow(h),source),setView=v=>transitionTo(()=>setViewNow(v),null,v==='hospitals'&&view==='detail');
const openHospital=(h,source)=>transitionTo(()=>{setViewNow('hospitals');showDetailNow(h)},source),addHospitalButton=(target,h,label)=>{const button=el('button','btn',label);button.type='button';button.style.animationDelay=`${Math.min(target.children.length,19)*25}ms`;button.setAttribute('data-hospital-id',h.hospital_id);button.addEventListener('click',()=>{const match=data.find(item=>item.hospital_id===button.getAttribute('data-hospital-id'));if(match)openHospital(match,button)});target.append(button)},importSummary=dashboardData.import_summary,importNode=$('import-summary'),reviewNode=$('channel-review');if(!importSummary)importNode.textContent='가져오기 기록이 없습니다.';else{const counts=el('p','',`신규 ${importSummary.inserted_count} · 변경 ${importSummary.updated_count} · 변경 없음 ${importSummary.unchanged_count}`);importNode.append(counts);const changedIds=[...new Set([...importSummary.inserted_hospital_ids,...importSummary.updated_hospital_ids])];if(!changedIds.length)importNode.append(el('p','empty','이번 가져오기에서 신규·변경된 병원이 없습니다.'));for(const id of changedIds){const hospital=data.find(item=>item.hospital_id===id);if(hospital)addHospitalButton(importNode,hospital,`${hospital.hospital_name} (${importSummary.inserted_hospital_ids.includes(id)?'신규':'변경'})`)}}const pendingHospitals=data.filter(h=>h.pending_channels.length||h.channel_candidates.length);if(!pendingHospitals.length)reviewNode.textContent='확인할 채널이 없습니다.';else for(const hospital of pendingHospitals)addHospitalButton(reviewNode,hospital,`${hospital.hospital_name} · 확인 필요`);for(const value of registeredProducts){const o=el('option','',value);o.value=value;$('product-filter').append(o)}for(const c of [...new Set(data.flatMap(h=>allChannels(h).map(x=>x.platform)))].sort()){const o=el('option','',c);o.value=c;$('platform-filter').append(o)}document.querySelectorAll('[data-view]').forEach(b=>b.addEventListener('click',()=>setView(b.dataset.view)));document.querySelectorAll('[data-tab]').forEach(b=>b.addEventListener('click',()=>{tab=b.dataset.tab;renderTab()}));$('back-list').addEventListener('click',()=>setView('hospitals'));$('search-filter').addEventListener('input',renderList);$('product-filter').addEventListener('change',renderList);$('platform-filter').addEventListener('change',renderList);$('script-close').addEventListener('click',closeScript);$('script-modal').addEventListener('click',e=>{if(e.target===$('script-modal'))closeScript()});document.addEventListener('keydown',e=>{if(e.key==='Escape')closeScript()});$('script-copy').addEventListener('click',async()=>{try{await navigator.clipboard.writeText($('script-text').textContent);$('script-status').textContent='복사했습니다.'}catch{$('script-status').textContent='복사할 수 없습니다. 스크립트를 직접 선택해 복사해 주세요.'}});renderDashboardKpis();renderList();renderRail()})();
</script></body></html>'''
    live_refresh = '''<style>html.restoring-dashboard *,html.restoring-dashboard *::before,html.restoring-dashboard *::after{animation:none!important;transition:none!important}#data-refresh-notice{position:fixed;right:20px;bottom:20px;z-index:10;padding:10px 16px;border-radius:12px;background:#34354b;color:white;box-shadow:0 5px 20px #34354b33;animation:modal-fade-in .2s ease both}@media(prefers-reduced-motion:reduce){#data-refresh-notice{animation:none}}</style><script>
(()=>{const stateKey='dashboard-refresh-state',noticeKey='dashboard-refresh-notice',safeStore=(fn)=>{try{return fn()}catch{return null}},save=()=>{const name=document.getElementById('detail-name').textContent,detail=document.getElementById('hospital-detail').hidden?null:window.__DASHBOARD_DATA__.hospitals.find(h=>h.hospital_name===name);const state={view:document.querySelector('.side-link.on')?.dataset.view||'dashboard',hospitalId:detail?.hospital_id||null,tab:document.querySelector('[data-tab].on')?.dataset.tab||'summary',search:document.getElementById('search-filter').value,product:document.getElementById('product-filter').value,platform:document.getElementById('platform-filter').value,x:scrollX,y:scrollY};safeStore(()=>sessionStorage.setItem(stateKey,JSON.stringify(state)))};const restore=()=>{const saved=safeStore(()=>sessionStorage.getItem(stateKey)),notice=safeStore(()=>sessionStorage.getItem(noticeKey));if(saved){safeStore(()=>sessionStorage.removeItem(stateKey));try{const state=JSON.parse(saved);document.documentElement.classList.add('restoring-dashboard');if(state.view)document.querySelector(`[data-view="${state.hospitalId?'hospitals':state.view}"]`)?.click();const search=document.getElementById('search-filter');search.value=state.search||'';search.dispatchEvent(new Event('input',{bubbles:true}));document.getElementById('product-filter').value=state.product||'';document.getElementById('platform-filter').value=state.platform||'';document.getElementById('product-filter').dispatchEvent(new Event('change',{bubbles:true}));if(state.hospitalId){const hospital=window.__DASHBOARD_DATA__.hospitals.find(h=>h.hospital_id===state.hospitalId);if(hospital){const row=[...document.querySelectorAll('#hospitals .hospital-row:not(.hospital-head)')].find(r=>r.firstElementChild?.textContent===hospital.hospital_name);row?.click();setTimeout(()=>{if(state.tab)document.querySelector(`[data-tab="${state.tab}"]`)?.click()},500)}}requestAnimationFrame(()=>{scrollTo(state.x||0,state.y||0);document.documentElement.classList.remove('restoring-dashboard')})}catch{document.documentElement.classList.remove('restoring-dashboard')}}if(notice){safeStore(()=>sessionStorage.removeItem(noticeKey));const n=document.createElement('div');n.id='data-refresh-notice';n.textContent=`데이터가 갱신되었습니다 (${notice})`;document.body.append(n);setTimeout(()=>n.remove(),4000)}};restore();let waitingForInput=false;const check=()=>{const script=document.createElement('script');script.src=`data.js?t=${Date.now()}`;script.onload=()=>{script.remove();const latest=window.__DASHBOARD_DATA__;if(latest?.data_version&&latest.data_version!==document.querySelector('script[src="data.js"]').dataset.version){if(document.activeElement?.matches('input,select,textarea')){waitingForInput=true;return}save();safeStore(()=>sessionStorage.setItem(noticeKey,new Date().toLocaleTimeString('ko-KR',{hour:'2-digit',minute:'2-digit'})));location.reload()}};script.onerror=()=>script.remove();document.head.append(script)};const initial=window.__DASHBOARD_DATA__;const initialScript=document.querySelector('script[src="data.js"]');if(initialScript)initialScript.dataset.version=initial.data_version||'';setInterval(check,5000);document.addEventListener('click',save,true);document.addEventListener('input',save,true);document.addEventListener('change',save,true);let scrollTimer;addEventListener('scroll',()=>{clearTimeout(scrollTimer);scrollTimer=setTimeout(save,150)});document.addEventListener('blur',()=>{if(waitingForInput&&!document.activeElement?.matches('input,select,textarea')){waitingForInput=false;check()}},true);addEventListener('beforeunload',save)})();
</script>'''
    live_refresh = live_refresh.replace(
        "document.getElementById('search-filter').value,product:document.getElementById('product-filter').value,platform:",
        "document.getElementById('search-filter').value,platform:",
    )
    live_refresh = live_refresh.replace(
        "document.getElementById('product-filter').value=state.product||'';document.getElementById('platform-filter').value=state.platform||'';document.getElementById('product-filter').dispatchEvent(new Event('change',{bubbles:true}));",
        "document.getElementById('platform-filter').value=state.platform||'';document.getElementById('platform-filter').dispatchEvent(new Event('change',{bubbles:true}));",
    )
    template = template.replace(
        '<button class="tab" data-tab="materials">제작 자료</button>',
        '<button class="tab" data-tab="materials">제작 자료</button><button class="tab" data-tab="public">공개 자료 분석</button>',
    )
    template = template.replace(
        'placeholder="병원명·지역·제품·콘텐츠 검색" aria-label="병원 검색"><select id="product-filter" aria-label="제품 필터"><option value="">전체 제품</option></select><select id="platform-filter"',
        'placeholder="병원명·지역·콘텐츠 검색" aria-label="병원 검색"><select id="platform-filter"',
    )
    template = template.replace(
        '<div id="basic-info" class="info-grid"></div><div id="hospital-tabs"',
        '<div id="basic-info" class="info-grid"></div><section class="glass review-panel" id="review-panel"></section><div id="hospital-tabs"',
    )
    template = template.replace(
        '</style><style>#hospital-management',
        '.review-panel textarea{width:100%;min-height:82px;border:1px solid var(--line);border-radius:10px;padding:10px;font:inherit;resize:vertical}.review-panel select{border:1px solid var(--line);border-radius:10px;padding:9px;font:inherit;background:#fff}.review-form{display:grid;gap:10px}.review-form label{font-weight:600}.review-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.review-channel-list{display:grid;gap:8px}.review-channel-row{display:flex;align-items:center;justify-content:space-between;gap:10px;border:1px solid var(--line);border-radius:10px;padding:9px;background:#fff9}.review-channel-row .btn{padding:6px 9px;font-size:12px}.review-panel .btn{margin-top:0}</style><style>#hospital-management',
    )
    template = template.replace(
        'grid-template-columns:2fr 1fr 1fr .7fr .7fr',
        'grid-template-columns:2fr 1fr 1fr 1fr .7fr .7fr',
    )
    template = template.replace(
        'const dashboardData=window.__DASHBOARD_DATA__,data=dashboardData.hospitals,registeredProducts=dashboardData.product_keywords;',
        'const dashboardData=window.__DASHBOARD_DATA__,data=dashboardData.hospitals;',
    )
    template = template.replace(
        'renderChannels=h=>{const list=allChannels(h);',
        'renderChannels=h=>{const list=activeChannels(h);',
    )
    template = template.replace('allChannels(h).length', 'activeChannels(h).length')
    template = template.replace('allChannels(h).some', 'activeChannels(h).some')
    template = template.replace('for(const c of allChannels(h))', 'for(const c of activeChannels(h))')
    template = template.replace(
        "const q=$('search-filter').value.trim().toLocaleLowerCase(),plat=$('platform-filter').value,product=$('product-filter').value,items=data.filter(h=>(!q||[h.hospital_name,h.hospital_id,h.region,h.address||'',...h.products,...h.contents.map(c=>c.title)].join(' ').toLocaleLowerCase().includes(q))&&(!plat||activeChannels(h).some(c=>c.platform===plat))&&(!product||h.products.includes(product)||h.contents.some(c=>c.matched_product===product)));",
        "const q=$('search-filter').value.trim().toLocaleLowerCase(),plat=$('platform-filter').value,items=data.filter(h=>(!q||[h.hospital_name,h.hospital_id,h.region,h.address||'',...h.contents.map(c=>c.title)].join(' ').toLocaleLowerCase().includes(q))&&(!plat||activeChannels(h).some(c=>c.platform===plat)));",
    )
    template = template.replace(
        "for(const label of ['병원명','지역','거래 상태','채널 수','콘텐츠 수'])",
        "for(const label of ['병원명','지역','거래 상태','검토 상태','채널 수','콘텐츠 수'])",
    )
    template = template.replace(
        "el('span','',h.contract_status),el('span','',String(activeChannels(h).length)),",
        "el('span','',h.contract_status),el('span','',reviewStatusLabel(reviewFor(h).review_status)),el('span','',String(activeChannels(h).length)),",
    )
    template = template.replace(
        "['전체 병원',data.length],['등록 제품',registeredProducts.length],['SNS 채널',totalChannels],['수집 콘텐츠',totalContents]",
        "['전체 병원',data.length],['SNS 채널',totalChannels],['공개 자료',totalContents],['검토 완료',data.filter(h=>reviewFor(h).review_status==='approved').length]",
    )
    template = template.replace(
        "el('span','tag',c.matched_product||'미분류')",
        "el('span','tag',contentStatusLabel(c.relevance_status))",
    )
    template = template.replace(
        "for(const value of registeredProducts){const o=el('option','',value);o.value=value;$('product-filter').append(o)}",
        '',
    )
    template = template.replace("$('product-filter').addEventListener('change',renderList);", '')
    template = template.replace(
        "document.getElementById('search-filter').value,product:document.getElementById('product-filter').value,platform:",
        "document.getElementById('search-filter').value,platform:",
    )
    template = template.replace(
        "document.getElementById('product-filter').value=state.product||'';document.getElementById('platform-filter').value=state.platform||'';document.getElementById('product-filter').dispatchEvent(new Event('change',{bubbles:true}));",
        "document.getElementById('platform-filter').value=state.platform||'';document.getElementById('platform-filter').dispatchEvent(new Event('change',{bubbles:true}));",
    )
    template = template.replace("수집된 관련 콘텐츠가 없습니다.", "수집된 온라인 콘텐츠가 없습니다.")
    template = template.replace(
        "el('span','tag',h.hospital_id)",
        "el('span','tag',h.hospital_id),el('span','tag orange',reviewStatusLabel(reviewFor(h).review_status))",
    )
    template = template.replace(
        "renderTab();renderRail();$('breadcrumb')",
        "renderReviewPanel(h);renderTab();renderRail();$('breadcrumb')",
    )
    template = template.replace(
        "el('div','rail-state',`AI 분석 상태 · ${h.briefing?'분석 완료':'분석 대기'}`));",
        "el('div','rail-state',`AI 분석 상태 · ${h.briefing?'분석 완료':'분석 대기'}`),el('div','rail-state',`내부 검토 상태 · ${reviewStatusLabel(reviewFor(h).review_status)}`));",
    )
    template = template.replace(
        "const list=activeChannels(h);if(!list.length)return el('div','empty','등록된 채널이 없습니다.');",
        "const list=activeChannels(h);if(!list.length)return el('div','empty','등록된 채널이 없습니다. 검토 패널에서 제외한 채널을 복원할 수 있습니다.');",
    )
    review_renderer = '''reviewStorageKey='hospital-marketing-review-v1',readReviewStore=()=>{try{if(typeof localStorage==='undefined')return{};const raw=localStorage.getItem(reviewStorageKey);const parsed=raw?JSON.parse(raw):{};return parsed&&typeof parsed==='object'?parsed:{}}catch{return{}}},writeReviewStore=store=>{try{if(typeof localStorage!=='undefined')localStorage.setItem(reviewStorageKey,JSON.stringify(store))}catch{}},reviewStatusLabels={not_started:'미검토',in_review:'검토 중',approved:'검토 완료'},reviewStatusLabel=status=>reviewStatusLabels[status]||'미검토',reviewFor=h=>{const store=readReviewStore(),saved=store[h.hospital_id]&&typeof store[h.hospital_id]==='object'?store[h.hospital_id]:{};return{summary:Object.prototype.hasOwnProperty.call(saved,'summary')?String(saved.summary??''):String(h.summary||''),planning_memo:Object.prototype.hasOwnProperty.call(saved,'planning_memo')?String(saved.planning_memo??''):String(h.planning_memo||''),review_status:Object.prototype.hasOwnProperty.call(saved,'review_status')?String(saved.review_status||'not_started'):String(h.review_status||'not_started'),excluded_channels:Array.isArray(saved.excluded_channels)?saved.excluded_channels.filter(Boolean):Array.isArray(h.excluded_channels)?h.excluded_channels.filter(Boolean):[]}},saveReviewState=(h,state)=>{const store=readReviewStore();store[h.hospital_id]={summary:String(state.summary??''),planning_memo:String(state.planning_memo??''),review_status:String(state.review_status||'not_started'),excluded_channels:[...new Set((state.excluded_channels||[]).filter(Boolean))]};writeReviewStore(store)},activeChannels=h=>{const excluded=new Set(reviewFor(h).excluded_channels);return allChannels(h).filter(channel=>channel.url&&!excluded.has(channel.url))},toggleChannelReview=(h,url,exclude)=>{const state=reviewFor(h),excluded=new Set(state.excluded_channels);if(exclude)excluded.add(url);else excluded.delete(url);saveReviewState(h,{...state,excluded_channels:[...excluded]});renderReviewPanel(h);renderTab();renderRail()},renderReviewPanel=h=>{const panel=$('review-panel');if(!panel)return;const state=reviewFor(h),summary=el('textarea','review-field'),memo=el('textarea','review-field'),status=el('select','review-field'),saveButton=el('button','btn','검토 내용 저장'),message=el('span','sub','');summary.id='review-summary-input';summary.setAttribute('aria-label','병원 요약');summary.value=state.summary;memo.id='planning-memo-input';memo.setAttribute('aria-label','기획 메모');memo.value=state.planning_memo;status.id='review-status-input';status.setAttribute('aria-label','내부 검토 상태');for(const [value,label] of Object.entries(reviewStatusLabels)){const option=el('option','',label);option.value=value;status.append(option)}status.value=state.review_status;const summaryLabel=el('label','', '병원 요약'),memoLabel=el('label','', '기획 메모'),statusLabel=el('label','', '내부 검토 상태');summaryLabel.htmlFor=summary.id;memoLabel.htmlFor=memo.id;statusLabel.htmlFor=status.id;const form=el('div','review-form');form.append(summaryLabel,summary,memoLabel,memo,statusLabel,status);const channelTitle=el('h3','',`공식 채널 검토 · 제외 ${state.excluded_channels.length}개`),channelList=el('div','review-channel-list');for(const channel of allChannels(h)){const excluded=state.excluded_channels.includes(channel.url),row=el('div','review-channel-row'),name=el('span','',`${channel.platform} · ${channel.channel_name}`),button=el('button','btn',excluded?'복원':'잘못 연결된 채널 제외');button.type='button';button.addEventListener('click',()=>toggleChannelReview(h,channel.url,!excluded));row.append(name,button);channelList.append(row)}if(!allChannels(h).length)channelList.append(el('div','empty','등록된 채널이 없습니다.'));const actions=el('div','review-actions');saveButton.type='button';saveButton.addEventListener('click',()=>{saveReviewState(h,{summary:summary.value,planning_memo:memo.value,review_status:status.value,excluded_channels:state.excluded_channels});message.textContent='저장했습니다. 이 대시보드를 다시 열거나 다시 생성해도 유지됩니다.';renderRail()});actions.append(saveButton,message);panel.replaceChildren(el('h2','', '담당자 검토'),el('p','sub','병원 요약과 기획 메모를 편집하고 내부 검토 상태를 기록합니다. 채널 제외는 이 병원에만 적용됩니다.'),form,channelTitle,channelList,actions)},'''
    review_renderer = review_renderer.replace("catch{return{}}", "catch(error){return{}}").replace("catch{}", "catch(error){}")
    template = template.replace("renderContents=h=>{", review_renderer + "renderContents=h=>{")
    public_material_renderer = '''fmtSec=v=>{const t=Math.max(0,Math.floor(v)),hh=Math.floor(t/3600),mm=Math.floor((t%3600)/60),ss=t%60,p=n=>String(n).padStart(2,'0');return hh?`${p(hh)}:${p(mm)}:${p(ss)}`:`${p(mm)}:${p(ss)}`},collectionStatusLabel=s=>({available:'수집 가능',access_restricted:'접근 제한',failed:'수집 실패'}[s]||s||'상태 미확인'),renderPublicMaterials=h=>{const wrap=el('div'),items=h.public_materials||[],statuses=h.public_collection_status||[];if(!items.length&&!statuses.length)return el('div','empty','수집된 공개 채널 자료가 없습니다.');if(statuses.length){wrap.append(el('h3','','수집 상태'));const statusGrid=el('div','two');for(const s of statuses){const sc=el('div','channel');sc.append(el('b','',s.platform),el('span',`tag ${s.status==='available'?'green':'orange'}`,collectionStatusLabel(s.status)));if(s.reason)sc.append(el('div','sub',`사유: ${s.reason}`));sc.append(el('div','sub',`수집 상태: ${s.status||'미확인'}${s.checked_at?` · 확인일: ${s.checked_at}`:''}`));statusGrid.append(sc)}wrap.append(statusGrid)}if(!items.length){wrap.append(el('div','empty','수집된 공개 채널 자료가 없습니다.'));return wrap}const table=el('table'),head=el('tr');for(const x of ['자료','플랫폼','게시일','확인일','수집 상태','분석 범위·상태'])head.append(el('th','',x));table.append(head);for(const m of items){const row=el('tr'),title=el('td');title.append(safeLink(m.title,m.url));row.append(title,el('td','',m.platform),el('td','',m.published_at||'날짜 미입력'),el('td','',m.checked_at||'확인일 미입력'),el('td','',collectionStatusLabel(m.collection_status)),el('td','',`${m.analysis_scope||'metadata'} · ${m.analysis_status||'분석 대기'}`));table.append(row)}wrap.append(table);for(const m of items){const card=el('article','channel'),titleLine=el('div');titleLine.append(safeLink(m.title,m.url));card.append(titleLine,el('div','sub',`${m.platform} · 게시일 ${m.published_at||'날짜 미입력'} · 확인일 ${m.checked_at||'확인일 미입력'} · 수집 상태 ${collectionStatusLabel(m.collection_status)} (${m.collection_status||'available'}) · 분석 ${m.analysis_scope||'metadata'} · ${m.analysis_status||'분석 대기'}`));const urlLine=el('div','sub','원본 URL: ');urlLine.append(safeLink(m.url,m.url));card.append(urlLine,el('div','sub',m.summary||m.description||'자료 요약 없음'));const values=[['주요 치료·시술',m.treatments],['공개 소개 장비',m.equipment_introduced],['진료 방식',m.care_methods],['상담 방식',m.consultation_methods],['예약 방식',m.reservation_methods],['콘텐츠 주제',m.topics]];for(const [label,valuesForLabel] of values)if(valuesForLabel?.length)card.append(el('div','sub',`${label}: ${valuesForLabel.join(', ')}`));if(m.equipment_usage?.length)card.append(el('div','sub',`실제 사용 빈도: ${m.equipment_usage.map(item=>`${item.equipment_name} · ${item.usage_frequency}${item.evidence?` (${item.evidence})`:''}`).join(', ')}`));const validEv=(m.evidence||[]).filter(item=>item.source_url);if(validEv.length){const evBox=el('div','sub');evBox.append(el('b','','근거 출처'));for(const item of validEv){const line=el('div','sub'),ts=item.start_seconds!=null?` · ${fmtSec(item.start_seconds)}${item.end_seconds!=null?`–${fmtSec(item.end_seconds)}`:''}`:'';line.append(document.createTextNode(`${item.category}${ts} · `),safeLink(item.source_url,item.source_url));if(item.quote)line.append(document.createTextNode(` · ${item.quote}`));evBox.append(line)}card.append(evBox)}if(m.analysis_error)card.append(el('div','sub',`분석 안내: ${m.analysis_error}`));wrap.append(card)}return wrap},'''
    public_material_renderer = '''fmtSec=v=>{const t=Math.max(0,Math.floor(v)),hh=Math.floor(t/3600),mm=Math.floor((t%3600)/60),ss=t%60,p=n=>String(n).padStart(2,'0');return hh?`${p(hh)}:${p(mm)}:${p(ss)}`:`${p(mm)}:${p(ss)}`},timestampUrl=(url,seconds)=>{if(seconds==null)return url;try{const parsed=new URL(url);parsed.searchParams.set('t',`${Math.max(0,Math.floor(seconds))}s`);return parsed.href}catch{return url}},collectionStatusLabel=s=>({available:'수집 가능',access_restricted:'접근 제한',failed:'수집 실패'}[s]||s||'상태 미확인'),renderPublicMaterials=h=>{const wrap=el('div'),items=h.public_materials||[],statuses=h.public_collection_status||[];if(!items.length&&!statuses.length)return el('div','empty','수집된 공개 채널 자료가 없습니다.');if(statuses.length){wrap.append(el('h3','','수집 상태'));const statusGrid=el('div','two');for(const s of statuses){const sc=el('div','channel');sc.append(el('b','',s.platform),el('span',`tag ${s.status==='available'?'green':'orange'}`,collectionStatusLabel(s.status)));if(s.reason)sc.append(el('div','sub',`사유: ${s.reason}`));sc.append(el('div','sub',`수집 상태: ${s.status||'미확인'}${s.checked_at?` · 확인일: ${s.checked_at}`:''}`));statusGrid.append(sc)}wrap.append(statusGrid)}if(!items.length){wrap.append(el('div','empty','수집된 공개 채널 자료가 없습니다.'));return wrap}const table=el('table'),head=el('tr');for(const x of ['자료','플랫폼','게시일','확인일','수집 상태','분석 범위·상태'])head.append(el('th','',x));table.append(head);for(const m of items){const row=el('tr'),title=el('td');title.append(safeLink(m.title,m.url));row.append(title,el('td','',m.platform),el('td','',m.published_at||'날짜 미입력'),el('td','',m.checked_at||'확인일 미입력'),el('td','',collectionStatusLabel(m.collection_status)),el('td','',`${m.analysis_scope||'metadata'} · ${m.analysis_status||'분석 대기'}`));table.append(row)}wrap.append(table);for(const m of items){const card=el('article','channel'),titleLine=el('div');titleLine.append(safeLink(m.title,m.url));card.append(titleLine,el('div','sub',`${m.platform} · 게시일 ${m.published_at||'날짜 미입력'} · 확인일 ${m.checked_at||'확인일 미입력'} · 수집 상태 ${collectionStatusLabel(m.collection_status)} (${m.collection_status||'available'}) · 분석 ${m.analysis_scope||'metadata'} · ${m.analysis_status||'분석 대기'}`));const urlLine=el('div','sub','원본 URL: ');urlLine.append(safeLink(m.url,m.url));card.append(urlLine,el('div','sub',m.summary||m.description||'자료 요약 없음'));const values=[['주요 치료·시술',m.treatments],['공개 소개 장비',m.equipment_introduced],['진료 방식',m.care_methods],['상담 방식',m.consultation_methods],['예약 방식',m.reservation_methods],['콘텐츠 주제',m.topics]];for(const [label,valuesForLabel] of values)if(valuesForLabel?.length)card.append(el('div','sub',`${label}: ${valuesForLabel.join(', ')}`));if(m.equipment_usage?.length)card.append(el('div','sub',`실제 사용 빈도: ${m.equipment_usage.map(item=>`${item.equipment_name} · ${item.usage_frequency}${item.evidence?` (${item.evidence})`:''}`).join(', ')}`));const validEv=(m.evidence||[]).filter(item=>item.source_url);if(validEv.length){const evBox=el('div','sub');evBox.append(el('b','','근거 출처'));for(const item of validEv){const line=el('div','sub'),timestampLabel=item.start_seconds!=null?`${fmtSec(item.start_seconds)}${item.end_seconds!=null?`–${fmtSec(item.end_seconds)}`:''}`:'원본',timestampNode=item.start_seconds!=null?safeLink(timestampLabel,timestampUrl(item.source_url,item.start_seconds)):safeLink(timestampLabel,item.source_url);line.append(document.createTextNode(`${item.category} · `),timestampNode,document.createTextNode(' · '),safeLink(item.source_url,item.source_url));if(item.quote)line.append(document.createTextNode(` · ${item.quote}`));evBox.append(line)}card.append(evBox)}if(m.analysis_error)card.append(el('div','sub',`분석 안내: ${m.analysis_error}`));wrap.append(card)}return wrap},'''
    public_material_renderer = public_material_renderer.replace("catch{return url}", "catch(error){return url}")
    template = template.replace(
        "renderContents=h=>{",
        "contentStatusLabel=s=>s==='needs_review'?'검토 필요':'수집됨'," + public_material_renderer + "renderContents=h=>{",
    )
    template = template.replace(
        "else if(tab==='collected')p.append(renderContents(h));else if(tab==='analysis')",
        "else if(tab==='collected')p.append(renderPublicMaterials(h),renderContents(h));else if(tab==='public')p.append(renderPublicMaterials(h));else if(tab==='analysis')",
    )
    template = template.replace(
        "[['SNS 채널 수',activeChannels(h).length],['수집 콘텐츠 수',h.contents.length],",
        "[['SNS 채널 수',activeChannels(h).length],['공개 자료 수',(h.public_materials||[]).length],",
    )
    template = template.replace(
        "const totalChannels=data.reduce((n,h)=>n+activeChannels(h).length,0),totalContents=data.reduce((n,h)=>n+h.contents.length,0);",
        "const totalChannels=data.reduce((n,h)=>n+activeChannels(h).length,0),totalContents=data.reduce((n,h)=>n+(h.public_materials||[]).length,0);",
    )
    template = template.replace(
        "['콘텐츠','플랫폼','게시일','제품 분류','상태']",
        "['콘텐츠','플랫폼','게시일','수집 상태']",
    )
    template = template.replace(
        "el('td','',c.matched_product||'미분류'),el('td','',c.relevance_status==='relevant'?'관련':'검토')",
        "el('td','',contentStatusLabel(c.relevance_status))",
    )
    template = template.replace(
        "if(!h){$('timeline').replaceChildren(el('div','rail-state','병원을 선택하면 업무 상태를 확인할 수 있습니다.'));",
        "if(!h){$('timeline').replaceChildren(el('div','rail-state',data.length?'병원을 선택하면 업무 상태를 확인할 수 있습니다.':'저장된 병원 조사 데이터가 없습니다.'));",
    )
    template = template.replace(
        "$('hospitals').replaceChildren(header,...items.map((h,index)=>{const row=el('div','hospital-row');row.style.animationDelay=`${Math.min(index,19)*25}ms`;row.append(el('b','',h.hospital_name),el('span','',h.region||'지역 미입력'),el('span','',h.contract_status),el('span','',reviewStatusLabel(reviewFor(h).review_status)),el('span','',String(activeChannels(h).length)),el('span','',String(h.contents.length)));row.addEventListener('click',()=>showDetail(h,row));return row}));",
        "if(!data.length){$('hospitals').replaceChildren(el('div','empty','저장된 병원 조사 데이터가 없습니다. 메인 화면에서 병원을 탐색·등록하거나 원본 파일을 가져와 주세요.'));return}if(!items.length){$('hospitals').replaceChildren(header,el('div','empty','검색 조건에 맞는 병원이 없습니다.'));return}$('hospitals').replaceChildren(header,...items.map((h,index)=>{const row=el('div','hospital-row');row.style.animationDelay=`${Math.min(index,19)*25}ms`;row.append(el('b','',h.hospital_name),el('span','',h.region||'지역 미입력'),el('span','',h.contract_status),el('span','',reviewStatusLabel(reviewFor(h).review_status)),el('span','',String(activeChannels(h).length)),el('span','',String(h.contents.length)));row.addEventListener('click',()=>showDetail(h,row));return row}));",
    )
    template = template.replace(
        "$('kpis').querySelectorAll('.kpi b').forEach(countUp)}",
        "$('kpis').querySelectorAll('.kpi b').forEach(countUp);const emptyState=$('empty-dashboard-state');if(emptyState)emptyState.hidden=data.length>0}",
    )
    template = template.replace(
        "for(const h of matches){const row=el('div','item');row.append(el('b','',h.hospital_name),el('div','sub',v==='channels'?`${activeChannels(h).length} 채널`:v==='collected'?`${h.contents.length} 콘텐츠`:v==='analysis'?(h.briefing||'분석 요약 없음'):'스크립트 자료'));row.addEventListener('click',()=>showDetail(h));panel.append(row)}}",
        "if(!matches.length)panel.append(el('div','empty',data.length?'표시할 항목이 없습니다.':'저장된 병원 조사 데이터가 없습니다.'));for(const h of matches){const row=el('div','item');row.append(el('b','',h.hospital_name),el('div','sub',v==='channels'?`${activeChannels(h).length} 채널`:v==='collected'?`${h.contents.length} 콘텐츠`:v==='analysis'?(h.briefing||'분석 요약 없음'):'스크립트 자료'));row.addEventListener('click',()=>showDetail(h));panel.append(row)}}",
    )
    template = template.replace("</body>", live_refresh + "</body>")
    return template.replace("__APP_VERSION__", APP_VERSION)


def _last_import_report(target_dir: Path) -> ImportReport | None:
    try:
        data = json.loads((Path(target_dir) / "reports" / "last-import.json").read_text(encoding="utf-8"))
        return ImportReport(
            inserted_count=data["inserted_count"],
            updated_count=data["updated_count"],
            unchanged_count=data["unchanged_count"],
            inserted_hospital_ids=data["inserted_hospital_ids"],
            updated_hospital_ids=data["updated_hospital_ids"],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_dashboard_files(
    output_path: Path,
    hospitals: list[dict],
    import_report: ImportReport | None,
) -> Path:
    payload = json.dumps(
        {
            "hospitals": hospitals,
            "import_summary": (
                {
                    "inserted_count": import_report.inserted_count,
                    "updated_count": import_report.updated_count,
                    "unchanged_count": import_report.unchanged_count,
                    "inserted_hospital_ids": import_report.inserted_hospital_ids,
                    "updated_hospital_ids": import_report.updated_hospital_ids,
                }
                if import_report is not None
                else None
            ),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    data_version = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    data = json.loads(payload)
    data["data_version"] = data_version
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    data_path = output_path.with_name("data.js")
    data_temp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=output_path.parent, prefix="data.", suffix=".tmp", delete=False) as handle:
            data_temp = Path(handle.name)
            handle.write(f"window.__DASHBOARD_DATA__ = {payload};")
        os.replace(data_temp, data_path)
    finally:
        if data_temp is not None and data_temp.exists():
            data_temp.unlink()
    html = _dashboard_html(payload)
    output_path.write_text(html, encoding="utf-8")
    return output_path


def render_empty_dashboard(output_path: Path) -> Path:
    return _write_dashboard_files(Path(output_path), [], None)


def render_dashboard(
    repository: Repository,
    output_path: Path,
    *,
    registered_products: Sequence[str] | None = None,
    import_report: ImportReport | None = None,
) -> Path:
    # Kept as an ignored compatibility argument for callers from older releases.
    del registered_products
    scripts_by_url = {script.content_url: script for script in repository.list_scripts()}
    hospitals = [_record(repository, hospital, scripts_by_url) for hospital in repository.list_hospitals()]
    if import_report is None and hospitals:
        import_report = _last_import_report(Path(output_path).parent.parent)
    return _write_dashboard_files(Path(output_path), hospitals, import_report)


def render_dashboard_for_target(
    target_dir: Path,
    *,
    import_report: ImportReport | None = None,
) -> tuple[Path, int]:
    target_dir = Path(target_dir)
    output_path = target_dir / "dashboard" / "index.html"
    db_path = target_dir / "data" / "app.db"
    if not db_path.is_file():
        return render_empty_dashboard(output_path), 0
    repository = Repository(db_path)
    try:
        repository.initialize()
        hospital_count = len(repository.list_hospitals())
        rendered = render_dashboard(repository, output_path, import_report=import_report)
    finally:
        repository.close()
    return rendered, hospital_count


def refresh_dashboard(
    repository: Repository,
    target_dir: Path,
    *,
    registered_products: Sequence[str] | None = None,
    import_report: ImportReport | None = None,
) -> Path:
    # Kept as an ignored compatibility argument for callers from older releases.
    del registered_products
    return render_dashboard(
        repository,
        Path(target_dir) / "dashboard" / "index.html",
        import_report=import_report,
    )
