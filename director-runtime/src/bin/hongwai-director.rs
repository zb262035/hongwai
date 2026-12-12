//! Standalone loopback Director supervisor entry point. Errors never echo input.
#[cfg(windows)]
mod entry {
    use hongwai_director_runtime::{credential_vault::CredentialVault, output_controller::{OutputController, OutputControllerConfig, OutputWindowMode}};
    use hongwai_director::{FrameDistributor, SourceRegistry};
    use hongwai_director_runtime::{auth::{AuthConfig, AuthPolicy}, com_worker::{ComWorkerClient, ComWorkerConfig}, deck_server::DeckServer, domain_api::DirectorApp, presentation::{DirectorHtmlBridge, DirectorPresentationRouter, NativePresentationBackend}, rustdesk_backend::RustDeskDllBackend, session_pool::{MockReceiverBackend, ReceiverBackend, SessionPool}, transport::{TransportConfig, TransportServer}};
    use std::{collections::HashMap, io::{Read, Write}, net::SocketAddr, sync::Arc, time::Duration};

    pub async fn run() -> Result<(), ()> {
        hongwai_director_runtime::output_window::ensure_per_monitor_dpi_awareness();
        let specs = [("cast-ffmpeg","HONGWAI_CAST_FFMPEG","dist/cast-tools/ffmpeg.exe"),("cast-listen","HONGWAI_CAST_LISTEN","0.0.0.0:22118"),("cast-slots","HONGWAI_CAST_SLOTS","win_1,win_2,win_3,win_4"),("output-fps","HONGWAI_OUTPUT_FPS","60"),("output-windows","HONGWAI_OUTPUT_WINDOWS","visible"),("bind","HONGWAI_DIRECTOR_BIND","127.0.0.1:35890"), ("deck-bind","HONGWAI_DECK_BIND","127.0.0.1:35891"), ("state-dir","HONGWAI_DIRECTOR_STATE_DIR","data/director"), ("deck-root","HONGWAI_DECK_ROOT","data/decks"), ("receiver-backend","HONGWAI_RECEIVER_BACKEND","mock"), ("com-mode","HONGWAI_COM_MODE","live"), ("python-exe","HONGWAI_PYTHON_EXE","C:/hongwai-next-tools/python-env/python.exe"), ("ack-timeout-ms","HONGWAI_ACK_TIMEOUT_MS","2000"), ("com-timeout-ms","HONGWAI_COM_TIMEOUT_MS","2000")];
        let mut config:HashMap<String,String> = specs.iter().map(|(key,env,default)| (key.to_string(),std::env::var(env).unwrap_or_else(|_|default.to_string()))).collect();
        let mut explicit_cast=std::env::var_os("HONGWAI_CAST_LISTEN").is_some();
        let mut args=std::env::args().skip(1);
        let mut eof=false;
        while let Some(arg)=args.next() {
            if arg=="--exit-on-stdin-eof" {eof=true;continue;}
            if arg=="--cast-listen" {explicit_cast=true;}
            let key=arg.strip_prefix("--").ok_or(())?;
            if !config.contains_key(key) {return Err(());}
            config.insert(key.into(),args.next().ok_or(())?);
        }
        let addr=|key:&str| -> Result<SocketAddr,()> {
            let addr:SocketAddr=config[key].parse().map_err(|_|())?;
            if addr.ip()!=std::net::Ipv4Addr::LOCALHOST && addr.ip()!=std::net::Ipv6Addr::LOCALHOST {return Err(());}
            if addr.port()==0 {return Err(());}
            Ok(addr)
        };
        let bind=addr("bind")?;let deck=addr("deck-bind")?;
        let duration=|key:&str| -> Result<Duration,()> {let n:u64=config[key].parse().map_err(|_|())?;if n==0 {return Err(());}Ok(Duration::from_millis(n))};
        let ack_timeout=duration("ack-timeout-ms")?;let com_timeout=duration("com-timeout-ms")?;
        if !matches!(config["com-mode"].as_str(),"live"|"mock"|"disabled") {return Err(());}
        let token=|key|std::env::var(key).map_err(|_|());
        let port=bind.port();let deck_port=deck.port();
        let policy=Arc::new(AuthPolicy::new(AuthConfig {
            operator_token:token("HONGWAI_OPERATOR_TOKEN")?,supervisor_token:token("HONGWAI_SUPERVISOR_TOKEN")?,recognition_token:token("HONGWAI_RECOGNITION_TOKEN")?,bridge_token:token("HONGWAI_BRIDGE_TOKEN")?,
            allowed_hosts:[format!("127.0.0.1:{port}"),format!("localhost:{port}"),format!("[::1]:{port}")].into(),
            allowed_console_origins:[format!("http://127.0.0.1:{port}"),format!("http://localhost:{port}")].into(),
            allowed_bridge_origins:[format!("http://localhost:{deck_port}"),format!("http://127.0.0.1:{deck_port}")].into(),..Default::default()
        }).map_err(|_|())?);
        let backend:Arc<dyn ReceiverBackend>=match config["receiver-backend"].as_str() {
            "mock"=>Arc::new(MockReceiverBackend::default()),
            "rustdesk"=>Arc::new(RustDeskDllBackend::load_live(std::env::var("HONGWAI_RUSTDESK_DLL").map_err(|_|())?,std::env::var("HONGWAI_RUSTDESK_PROFILE_DIR").map_err(|_|())?).map_err(|_|())?),
            _=>return Err(())
        };
        std::fs::create_dir_all(&config["state-dir"]).map_err(|_|())?;
        let vault=Arc::new(CredentialVault::open_or_create(std::path::Path::new(&config["state-dir"]).join("credentials.dpapi.json")).map_err(|_|())?);
        let fps:u64=config["output-fps"].parse().map_err(|_|())?;if !(15..=120).contains(&fps){return Err(());}
        let cast=if config["cast-listen"]!="off" && (config["receiver-backend"]=="rustdesk" || explicit_cast) && std::path::Path::new(&config["cast-ffmpeg"]).is_file() {
            Some(Arc::new(hongwai_director_runtime::lan_cast_backend::LanCastBackend::new(config["cast-ffmpeg"].clone().into()).map_err(|_|())?))
        } else {None};
        let pool=Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()),Arc::new(FrameDistributor::new()),backend,Some(vault.clone())));
        if let Some(cast)=&cast {pool.set_push_backend(cast.clone());}
        let html=Arc::new(DirectorHtmlBridge::default());
        let com=if config["com-mode"]=="disabled" {None} else {Some(Arc::new(ComWorkerClient::new(ComWorkerConfig {python_exe:config["python-exe"].clone().into(),mode:config["com-mode"].clone(),request_timeout:com_timeout,..Default::default()})))};
        let native=com.as_ref().map(|c|c.clone() as Arc<dyn NativePresentationBackend>);
        let mut router=DirectorPresentationRouter::new(html.clone(),native);router.ack_timeout=ack_timeout;
        let enumerate:hongwai_director_runtime::domain_api::OutputEnumerator=Arc::new(hongwai_director::enumerate_windows_outputs);
        let app=DirectorApp::open(&config["state-dir"],pool,enumerate.clone(),Arc::new(router),policy.clone()).map_err(|_|())?.with_vault(vault);
        let mode=match config["output-windows"].as_str() {"visible"=>OutputWindowMode::Visible,"hidden"=>OutputWindowMode::Hidden,"off"=>OutputWindowMode::Off,_=>return Err(())};
        let output_controller=Arc::new(OutputController::start(app.overlays.clone(),app.layout_manager.clone(),app.output_manager.clone(),app.pool.inner.clone(),enumerate,OutputControllerConfig {mode,frame_interval:Duration::from_nanos(1_000_000_000/fps),..Default::default()}).map_err(|_|())?);
        let mut app=app.with_output_controller(output_controller.clone());
        match hongwai_director_runtime::hotkey_ingress::HotkeyService::open(&app.state_dir) {
            Ok(service)=>app.hotkeys=Some(Arc::new(service)),
            Err(_)=>eprintln!("hotkey_storage_error"),
        }
        let app=Arc::new(app);
        if let Some(service)=&app.hotkeys {
            if service.attach(&app).is_err() {eprintln!("hotkey_listener_unavailable");}
        }
        if let Some(backend)=cast {
            let address:std::net::SocketAddrV4=config["cast-listen"].parse().map_err(|_|())?;
            let slots:Vec<String>=config["cast-slots"].split(',').map(str::to_owned).collect();
            let slots:[String;4]=slots.try_into().map_err(|_|())?;
            match hongwai_director_runtime::lan_cast_ingress::CastIngress::start(hongwai_director_runtime::lan_cast_ingress::CastIngressConfig {bind_ip:*address.ip(),base_port:address.port(),slots},backend,Arc::downgrade(&app),app.cast_passphrase().map_err(|_|())?).await {
                Ok(ingress) => { *app.cast_ingress.lock().unwrap_or_else(|e|e.into_inner())=Some(Arc::new(ingress)); }
                Err(_) => { eprintln!("cast_ingress_bind_failed"); }
            }
        }
        let shutdown_app=app.clone();
        std::fs::create_dir_all(&config["deck-root"]).map_err(|_|())?;
        let mut decks=DeckServer::start_with_control_port(&config["deck-root"],deck,bind.port()).await.map_err(|_|())?;
        let (expiry_tx,expiry_rx)=tokio::sync::oneshot::channel();
        let expiry=tokio::spawn(DirectorApp::run_expiry(app.authority.clone(),expiry_rx));
        let mut server=TransportServer::start(TransportConfig {bind_addr:bind,..Default::default()},policy,app,html).await.map_err(|_|())?;
        println!("{}",serde_json::json!({"ready":true,"control_addr":server.addr.to_string(),"deck_addr":decks.addr.to_string(),"receiver_backend":config["receiver-backend"],"com_mode":config["com-mode"]}));
        std::io::stdout().flush().map_err(|_|())?;
        let (tx,rx)=tokio::sync::oneshot::channel::<()>();
        if eof {std::thread::spawn(move || {let mut buf=[0;1024];while matches!(std::io::stdin().read(&mut buf),Ok(n) if n>0) {}let _=tx.send(());});} else {std::mem::forget(tx);}
        tokio::select! {_=tokio::signal::ctrl_c()=>{},_=rx=>{}}
        let _=expiry_tx.send(());
        let _=expiry.await;
        if let Some(service)=&shutdown_app.hotkeys {service.shutdown();}
        let transport_result=server.shutdown().await;
        let deck_result=decks.shutdown().await;
        shutdown_app.cast_ingress.lock().unwrap_or_else(|e|e.into_inner()).take();
        output_controller.shutdown();
        if let Some(com)=com {let _=com.shutdown().await;}
        transport_result.map_err(|_|())?;deck_result.map_err(|_|())?;
        Ok(())
    }
}
#[tokio::main]
async fn main() {
    #[cfg(windows)]
    let result=entry::run().await;
    #[cfg(not(windows))]
    let result:Result<(),()>=Err(());
    if result.is_err() {eprintln!("director_startup_or_shutdown_failed");std::process::exit(1);}
}
