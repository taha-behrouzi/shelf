from datetime import datetime, timedelta, timezone
from pathlib import Path
import re, secrets, hashlib, io, os
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import select, func, or_
from PIL import Image, ImageOps, UnidentifiedImageError
from app.db import get_db, engine, Base
from app.models import User, Store, Product, ProductImage, Category, Inquiry, Subscription, AuthSession, AuditLog
from app.security import hash_password, verify_password, token, digest, csrf_hash, csrf_valid
from app.config import settings

app=FastAPI(title="Shelf", docs_url=None if settings.app_env=="production" else "/docs", redoc_url=None)
BASE=Path(__file__).parent
MEDIA=Path(settings.media_root); MEDIA.mkdir(parents=True,exist_ok=True)
templates=Jinja2Templates(directory=str(BASE/"templates"))
app.mount("/static",StaticFiles(directory=str(BASE/"static")),name="static")

CATEGORIES=[("jewelry","زیورآلات"),("bags","کیف و کوله"),("home-decor","دکوراسیون خانه"),("gift-sets","ست هدیه"),("accessories","اکسسوری"),("art","آثار هنری")]
RESERVED={"admin","api","catalog","login","logout","signup","seller","static","media","healthz","privacy","terms","robots.txt"}
@app.on_event("startup")
def seed_categories():
    with Session(engine) as db:
        for slug,name in CATEGORIES:
            if not db.scalar(select(Category).where(Category.slug==slug)): db.add(Category(slug=slug,name_fa=name))
        db.commit()

def ctx(request, **kw):
    return {"request":request,"user":getattr(request.state,"user",None),"csrf":getattr(request.state,"csrf", ""),**kw}
@app.middleware("http")
async def security_and_session(request:Request, call_next):
    request.state.user=None; request.state.auth_session=None; request.state.csrf=""
    raw=request.cookies.get("shelf_session")
    if raw:
        with Session(engine) as db:
            s=db.scalar(select(AuthSession).where(AuthSession.token_hash==digest(raw),AuthSession.revoked_at.is_(None)))
            now=datetime.now(timezone.utc)
            if s and s.expires_at.replace(tzinfo=timezone.utc)>now and s.last_seen_at.replace(tzinfo=timezone.utc)>now-timedelta(minutes=30):
                u=db.get(User,s.user_id)
                if u and u.is_active:
                    request.state.user=u; request.state.auth_session=s; request.state.csrf=s.csrf_hash
                    if (now-s.last_seen_at.replace(tzinfo=timezone.utc)).total_seconds()>60: s.last_seen_at=now; db.commit()
    response=await call_next(request)
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"]="DENY"
    response.headers["Content-Security-Policy"]="default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    return response

def require_user(request:Request):
    if not request.state.user: raise HTTPException(303,headers={"Location":"/login"})
    return request.state.user
def require_admin(request:Request):
    u=require_user(request)
    if u.role!="admin": raise HTTPException(404)
    return u
def check_csrf(request:Request, value:str):
    s=request.state.auth_session
    if not s or not csrf_valid(value,s.csrf_hash): raise HTTPException(403,"درخواست نامعتبر است.")
def new_session(db,user):
    raw=token(); csrf=token(); now=datetime.now(timezone.utc)
    db.add(AuthSession(user_id=user.id,token_hash=digest(raw),csrf_hash=csrf_hash(csrf),created_at=now,last_seen_at=now,expires_at=now+timedelta(hours=12)))
    return raw
def slugify(v):
    v=v.strip().lower(); v=re.sub(r"[^a-z0-9-]+","-",v); return re.sub(r"-+","-",v).strip("-")
def active_subscription(db,store):
    sub=db.scalar(select(Subscription).where(Subscription.store_id==store.id,Subscription.status=="active").order_by(Subscription.id.desc()))
    if sub and sub.plan=="pro" and sub.ends_at and sub.ends_at.replace(tzinfo=timezone.utc)<=datetime.now(timezone.utc):
        sub.status="expired"; db.add(Subscription(store_id=store.id,plan="free",status="active",starts_at=datetime.now(timezone.utc),product_limit=10)); db.commit(); sub=db.scalar(select(Subscription).where(Subscription.store_id==store.id,Subscription.status=="active"))
    return sub
def owner_store(db,user):
    store=db.scalar(select(Store).where(Store.owner_user_id==user.id))
    if not store: raise HTTPException(404)
    return store
def save_image(upload:UploadFile):
    raw=upload.file.read(2*1024*1024+1)
    if not raw or len(raw)>2*1024*1024: raise ValueError("تصویر باید حداکثر ۲ مگابایت باشد.")
    try:
        im=Image.open(io.BytesIO(raw)); im.verify(); im=Image.open(io.BytesIO(raw)); im=ImageOps.exif_transpose(im).convert("RGB")
        if im.width>4000 or im.height>4000 or im.width*im.height>16_000_000: raise ValueError("ابعاد تصویر بیش از حد مجاز است.")
        im.thumbnail((1800,1800)); out=io.BytesIO(); im.save(out,format="WEBP",quality=84,method=5)
        data=out.getvalue()
        if len(data)>2*1024*1024: raise ValueError("حجم تصویر پردازش‌شده بیش از حد مجاز است.")
    except (UnidentifiedImageError,OSError): raise ValueError("فایل تصویر معتبر نیست.")
    key=secrets.token_hex(24)+".webp"; (MEDIA/key).write_bytes(data); return key,len(data)

def page(request,name,**kw): return templates.TemplateResponse(name,ctx(request,**kw))
@app.get("/healthz")
def health(db:Session=Depends(get_db)):
    try: db.execute(select(1)); return {"status":"ok","database":"ok"}
    except Exception: raise HTTPException(503,"unavailable")
@app.get("/",response_class=HTMLResponse)
def home(request:Request,db:Session=Depends(get_db)):
    products=db.scalars(select(Product).join(Store).where(Product.is_active==True,Store.is_public==True,Store.onboarding_completed_at.is_not(None)).order_by(Product.created_at.desc()).limit(8)).all()
    return page(request,"public/home.html",products=products)
@app.get("/privacy")
def privacy(request:Request): return page(request,"public/legal.html",title="حریم خصوصی",body="متن نهایی سیاست حریم خصوصی باید پیش از انتشار عمومی توسط مالک سرویس بررسی و تکمیل شود. اطلاعات فرم‌های درخواست برای نمایش به فروشنده همان فروشگاه ذخیره می‌شود.")
@app.get("/terms")
def terms(request:Request): return page(request,"public/legal.html",title="شرایط استفاده",body="این متن نمونه است و شرایط نهایی باید پیش از انتشار عمومی بررسی و جایگزین شود.")
@app.get("/signup")
def signup_page(request:Request): return page(request,"auth/signup.html")
@app.post("/signup")
def signup(request:Request,full_name:str=Form(...),instagram_handle:str=Form(...),store_name:str=Form(...),password:str=Form(...),password_confirm:str=Form(...),db:Session=Depends(get_db)):
    handle=instagram_handle.strip().removeprefix("@").lower(); name=full_name.strip(); store_name=store_name.strip()
    if len(name)<2 or len(name)>120 or len(handle)<2 or len(handle)>60 or not re.fullmatch(r"[a-z0-9._]+",handle) or len(store_name)<2 or len(store_name)>120 or len(password)<8 or password!=password_confirm:
        return page(request,"auth/signup.html",error="اطلاعات واردشده معتبر نیست یا رمزها یکسان نیستند.")
    if db.scalar(select(User).where(func.lower(User.instagram_handle)==handle)): return page(request,"auth/signup.html",error="این شناسه اینستاگرام قبلاً ثبت شده است.")
    user=User(full_name=name,instagram_handle=handle,password_hash=hash_password(password),role="seller")
    db.add(user); db.flush(); slug=slugify(store_name) or "store"; base=slug; i=2
    while slug in RESERVED or db.scalar(select(Store.id).where(Store.slug==slug)):
        slug=f"{base}-{i}"; i+=1
    store=Store(owner_user_id=user.id,name=store_name,slug=slug,is_public=False); db.add(store); db.flush(); db.add(Subscription(store_id=store.id,plan="free",status="active",product_limit=10)); raw=new_session(db,user); db.commit()
    resp=RedirectResponse("/seller/onboarding",303); resp.set_cookie("shelf_session",raw,httponly=True,secure=settings.cookie_secure,samesite="lax",max_age=43200,path="/"); return resp
@app.get("/login")
def login_page(request:Request): return page(request,"auth/login.html")
@app.post("/login")
def login(request:Request,identifier:str=Form(...),password:str=Form(...),db:Session=Depends(get_db)):
    ident=identifier.strip().lower().removeprefix("@"); user=db.scalar(select(User).where(or_(func.lower(User.instagram_handle)==ident,func.lower(User.email)==ident),User.is_active==True))
    if not user or not verify_password(user.password_hash,password): return page(request,"auth/login.html",error="شناسه یا رمز عبور اشتباه است.")
    raw=new_session(db,user); user.last_login_at=datetime.now(timezone.utc); db.commit(); dest="/admin" if user.role=="admin" else "/seller/dashboard"
    if user.role=="seller" and not user.store.onboarding_completed_at: dest="/seller/onboarding"
    resp=RedirectResponse(dest,303); resp.set_cookie("shelf_session",raw,httponly=True,secure=settings.cookie_secure,samesite="lax",max_age=43200,path="/"); return resp
@app.post("/logout")
def logout(request:Request,csrf:str=Form(...),db:Session=Depends(get_db)):
    check_csrf(request,csrf); s=db.get(AuthSession,request.state.auth_session.id); s.revoked_at=datetime.now(timezone.utc); db.commit(); resp=RedirectResponse("/",303); resp.delete_cookie("shelf_session",path="/"); return resp
@app.get("/seller/onboarding")
def onboarding_page(request:Request,user:User=Depends(require_user),db:Session=Depends(get_db)):
    if user.role!="seller": raise HTTPException(404)
    store=owner_store(db,user); cats=db.scalars(select(Category).order_by(Category.id)).all(); return page(request,"seller/onboarding.html",store=store,categories=cats)
@app.post("/seller/onboarding")
def onboarding(request:Request,name:str=Form(...),description:str=Form(""),slug:str=Form(...),category_id:int=Form(...),csrf:str=Form(...),user:User=Depends(require_user),db:Session=Depends(get_db)):
    check_csrf(request,csrf); store=owner_store(db,user); slug=slugify(slug)
    if store.onboarding_completed_at: raise HTTPException(409)
    if len(name.strip())<2 or len(name)>120 or len(description)>2000 or len(slug)<3 or len(slug)>63 or slug in RESERVED or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*",slug) or db.scalar(select(Store.id).where(Store.slug==slug)): return page(request,"seller/onboarding.html",store=store,categories=db.scalars(select(Category)).all(),error="اطلاعات فروشگاه یا نشانی آن معتبر نیست.")
    if not db.get(Category,category_id): raise HTTPException(400)
    store.name=name.strip(); store.description=description.strip(); store.slug=slug; store.primary_category_id=category_id; store.onboarding_completed_at=datetime.now(timezone.utc); store.is_public=True; db.commit(); return RedirectResponse("/seller/dashboard",303)
@app.get("/seller/dashboard")
def dashboard(request:Request,user:User=Depends(require_user),db:Session=Depends(get_db)):
    if user.role!="seller": raise HTTPException(404)
    store=owner_store(db,user); sub=active_subscription(db,store); products=db.scalars(select(Product).where(Product.store_id==store.id,Product.is_active==True).order_by(Product.created_at.desc())).all(); inquiries=db.scalars(select(Inquiry).where(Inquiry.store_id==store.id).order_by(Inquiry.created_at.desc()).limit(5)).all(); return page(request,"seller/dashboard.html",store=store,products=products,inquiries=inquiries,sub=sub)
@app.get("/seller/products")
def products_page(request:Request,user:User=Depends(require_user),db:Session=Depends(get_db)):
    store=owner_store(db,user); products=db.scalars(select(Product).options(joinedload(Product.images)).where(Product.store_id==store.id,Product.is_active==True).order_by(Product.created_at.desc())).unique().all(); return page(request,"seller/products.html",store=store,products=products)
@app.get("/seller/products/new")
def product_new(request:Request,user:User=Depends(require_user),db:Session=Depends(get_db)):
    return page(request,"seller/product_form.html",categories=db.scalars(select(Category)).all(),product=None)
@app.post("/seller/products/new")
async def product_create(request:Request,title:str=Form(...),description:str=Form(...),price_toman:int=Form(...),category_id:int=Form(...),sku:str=Form(""),is_available:bool=Form(False),csrf:str=Form(...),images:list[UploadFile]=File(...),user:User=Depends(require_user),db:Session=Depends(get_db)):
    check_csrf(request,csrf); store=owner_store(db,user); sub=active_subscription(db,store); count=db.scalar(select(func.count(Product.id)).where(Product.store_id==store.id,Product.is_active==True)) or 0
    if sub.plan=="free" and count>=10: return page(request,"seller/product_form.html",categories=db.scalars(select(Category)).all(),error="در پلن رایگان حداکثر ۱۰ محصول فعال دارید.")
    if len(title.strip())<1 or len(title)>160 or len(description)>5000 or price_toman<=0 or not db.get(Category,category_id) or not 1<=len(images)<=5: return page(request,"seller/product_form.html",categories=db.scalars(select(Category)).all(),error="اطلاعات محصول یا تعداد تصاویر معتبر نیست.")
    keys=[]
    try:
        for up in images:
            key,size=save_image(up); keys.append((key,size))
        p=Product(store_id=store.id,category_id=category_id,title=title.strip(),description=description.strip(),price_toman=price_toman,sku=sku.strip() or None,is_available=is_available); db.add(p); db.flush()
        for idx,(key,size) in enumerate(keys): db.add(ProductImage(product_id=p.id,storage_key=key,size_bytes=size,sort_order=idx))
        db.commit()
    except Exception:
        db.rollback()
        for key,_ in keys: (MEDIA/key).unlink(missing_ok=True)
        raise
    return RedirectResponse("/seller/products",303)
@app.post("/seller/products/{product_id}/delete")
def product_delete(request:Request,product_id:int,csrf:str=Form(...),user:User=Depends(require_user),db:Session=Depends(get_db)):
    check_csrf(request,csrf); store=owner_store(db,user); p=db.scalar(select(Product).where(Product.id==product_id,Product.store_id==store.id,Product.is_active==True))
    if not p: raise HTTPException(404)
    p.is_active=False; db.commit(); return RedirectResponse("/seller/products",303)
@app.get("/seller/inquiries")
def inbox(request:Request,status:str="",user:User=Depends(require_user),db:Session=Depends(get_db)):
    store=owner_store(db,user); q=select(Inquiry).where(Inquiry.store_id==store.id)
    if status in {"new","answered","resolved"}: q=q.where(Inquiry.status==status)
    items=db.scalars(q.order_by(Inquiry.created_at.desc())).all(); return page(request,"seller/inquiries.html",items=items,status=status)
@app.post("/seller/inquiries/{inquiry_id}")
def inquiry_update(request:Request,inquiry_id:int,status:str=Form(...),seller_note:str=Form(""),csrf:str=Form(...),user:User=Depends(require_user),db:Session=Depends(get_db)):
    check_csrf(request,csrf); store=owner_store(db,user); item=db.scalar(select(Inquiry).where(Inquiry.id==inquiry_id,Inquiry.store_id==store.id))
    if not item or status not in {"new","answered","resolved"} or len(seller_note)>2000: raise HTTPException(400)
    item.status=status; item.seller_note=seller_note.strip() or None; db.commit(); return RedirectResponse("/seller/inquiries",303)
@app.get("/catalog")
def catalog(request:Request,q:str="",category:str="",availability:str="",min_price:int|None=None,max_price:int|None=None,page_num:int=1,db:Session=Depends(get_db)):
    query=select(Product).join(Store).options(joinedload(Product.images),joinedload(Product.store)).where(Product.is_active==True,Store.is_public==True,Store.onboarding_completed_at.is_not(None))
    if q.strip(): query=query.where(or_(Product.title.ilike(f"%{q.strip()}%"),Product.description.ilike(f"%{q.strip()}%")))
    if category: query=query.join(Category).where(Category.slug==category)
    if availability=="available": query=query.where(Product.is_available==True)
    if availability=="unavailable": query=query.where(Product.is_available==False)
    if min_price is not None: query=query.where(Product.price_toman>=min_price)
    if max_price is not None: query=query.where(Product.price_toman<=max_price)
    items=db.scalars(query.order_by(Product.created_at.desc()).offset((max(1,page_num)-1)*12).limit(12)).unique().all(); return page(request,"public/catalog.html",products=items,q=q)
@app.get("/media/{key}")
def media(key:str):
    if not re.fullmatch(r"[a-f0-9]{48}\.webp",key): raise HTTPException(404)
    path=MEDIA/key
    if not path.is_file(): raise HTTPException(404)
    return FileResponse(path,media_type="image/webp",headers={"Cache-Control":"public, max-age=86400"})
@app.get("/{slug}/p/{product_id}")
def product_public(request:Request,slug:str,product_id:int,db:Session=Depends(get_db)):
    store=db.scalar(select(Store).where(Store.slug==slug,Store.is_public==True,Store.onboarding_completed_at.is_not(None)))
    if not store: raise HTTPException(404)
    p=db.scalar(select(Product).options(joinedload(Product.images),joinedload(Product.category)).where(Product.id==product_id,Product.store_id==store.id,Product.is_active==True))
    if not p: raise HTTPException(404)
    anon=request.cookies.get("shelf_anon_csrf") or token()
    response=templates.TemplateResponse("public/product.html",ctx(request,store=store,product=p,anon_csrf=anon))
    if not request.cookies.get("shelf_anon_csrf"):
        response.set_cookie("shelf_anon_csrf",anon,httponly=False,secure=settings.cookie_secure,samesite="lax",max_age=3600,path="/")
    return response
@app.post("/{slug}/p/{product_id}/inquire")
def inquire(request:Request,slug:str,product_id:int,name:str=Form(...),instagram:str=Form(""),phone:str=Form(""),email:str=Form(""),message:str=Form(...),website:str=Form(""),csrf:str=Form(...),db:Session=Depends(get_db)):
    cookie=request.cookies.get("shelf_anon_csrf","")
    origin=request.headers.get("origin","")
    if not cookie or not secrets.compare_digest(cookie,csrf) or (origin and origin.rstrip("/")!=str(request.base_url).rstrip("/")) or website: raise HTTPException(403)
    store=db.scalar(select(Store).where(Store.slug==slug,Store.is_public==True,Store.onboarding_completed_at.is_not(None)))
    p=db.scalar(select(Product).where(Product.id==product_id,Product.store_id==store.id,Product.is_active==True)) if store else None
    if not p: raise HTTPException(404)
    if len(name.strip())<2 or len(name)>120 or len(message.strip())<1 or len(message)>2000 or (not instagram.strip() and not phone.strip()): raise HTTPException(400,"اطلاعات فرم معتبر نیست.")
    item=Inquiry(store_id=store.id,product_id=p.id,product_title_snapshot=p.title,product_price_snapshot_toman=p.price_toman,customer_name=name.strip(),customer_instagram=instagram.strip().removeprefix("@").lower() or None,customer_phone=phone.strip() or None,customer_email=email.strip() or None,message=message.strip(),status="new"); db.add(item); db.commit(); return RedirectResponse(f"/{slug}/p/{product_id}?sent=1",303)
@app.get("/{slug}")
def store_public(request:Request,slug:str,db:Session=Depends(get_db)):
    store=db.scalar(select(Store).where(Store.slug==slug,Store.is_public==True,Store.onboarding_completed_at.is_not(None)))
    if not store: raise HTTPException(404)
    products=db.scalars(select(Product).options(joinedload(Product.images)).where(Product.store_id==store.id,Product.is_active==True).order_by(Product.created_at.desc())).unique().all(); return page(request,"public/store.html",store=store,products=products)
@app.get("/admin")
def admin_home(request:Request,user:User=Depends(require_admin),db:Session=Depends(get_db)):
    stores=db.scalars(select(Store).options(joinedload(Store.owner)).order_by(Store.created_at.desc())).all(); return page(request,"admin/index.html",stores=stores)
@app.post("/admin/stores/{store_id}/plan")
def admin_plan(request:Request,store_id:int,plan:str=Form(...),ends_at:str=Form(""),csrf:str=Form(...),user:User=Depends(require_admin),db:Session=Depends(get_db)):
    check_csrf(request,csrf); store=db.get(Store,store_id)
    if not store or plan not in {"free","pro"}: raise HTTPException(400)
    end=None
    if plan=="pro":
        try: end=datetime.fromisoformat(ends_at).replace(tzinfo=timezone.utc)
        except Exception: raise HTTPException(400,"تاریخ پایان نامعتبر است.")
        if end<=datetime.now(timezone.utc): raise HTTPException(400)
    old=db.scalar(select(Subscription).where(Subscription.store_id==store.id,Subscription.status=="active"));
    if old: old.status="expired"
    db.add(Subscription(store_id=store.id,plan=plan,status="active",starts_at=datetime.now(timezone.utc),ends_at=end,product_limit=10 if plan=="free" else None)); db.add(AuditLog(actor_user_id=user.id,action="subscription.changed",entity_type="store",entity_id=str(store.id))); db.commit(); return RedirectResponse("/admin",303)
