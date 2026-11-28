const $ = (s, root=document) => root.querySelector(s);
const money = n => new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',maximumFractionDigits:0}).format(n);
const serviceGrid = $('#service-grid'), serviceSelect = $('#service-select');
fetch('/api/services').then(r=>r.json()).then(services=>{
  serviceGrid.innerHTML = '';
  services.forEach((s,i)=>{
    const article=document.createElement('article'); article.className='service-card';
    article.innerHTML=`<div class="service-art service-art-${(i%4)+1}"><span>0${i+1}</span><b>${['✳','◌','✧','✺','○','✳'][i%6]}</b></div><div class="service-meta"><div><h3>${escapeHTML(s.name)}</h3><p>${escapeHTML(s.description)}</p></div><span class="service-arrow">↗</span></div><div class="service-bottom"><span>${s.duration} MIN</span><strong>${money(s.price)}</strong></div><button class="service-book" data-service="${s.id}">Choose this ritual <span>↗</span></button>`;
    serviceGrid.appendChild(article);
    const option=document.createElement('option'); option.value=s.id; option.textContent=`${s.name} — ${money(s.price)} · ${s.duration} min`; serviceSelect.appendChild(option);
  });
  document.querySelectorAll('[data-service]').forEach(b=>b.addEventListener('click',()=>{serviceSelect.value=b.dataset.service;$('#booking').scrollIntoView({behavior:'smooth'});}));
}).catch(()=>{serviceGrid.innerHTML='<p>Our service menu is temporarily unavailable. Please try again shortly.</p>';});
function escapeHTML(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
$('#year').textContent=new Date().getFullYear();
$('#appointment-date').min=new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10);
$('.menu-toggle').addEventListener('click',()=>$('.desktop-nav').classList.toggle('nav-open'));
$('#booking-form').addEventListener('submit',async e=>{
 e.preventDefault(); const form=e.currentTarget, msg=$('#booking-message'), btn=form.querySelector('button[type=submit]');
 msg.className='form-message';msg.textContent='Sending your request…';btn.disabled=true;
 const data=Object.fromEntries(new FormData(form));
 try{
  const res=await fetch('/api/bookings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  const body=await res.json(); if(!res.ok)throw new Error(body.error||'Unable to submit your request.');
  msg.className='form-message success';msg.textContent=`Request received. Your reference is ${body.reference}. The salon will review and confirm your appointment.`;
  form.reset();$('#appointment-date').min=new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10);
 }catch(err){msg.className='form-message error';msg.textContent=err.message||'Something went wrong. Please try again.';}
 finally{btn.disabled=false;}
});
