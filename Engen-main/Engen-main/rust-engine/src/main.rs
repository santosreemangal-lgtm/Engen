//! Read-only Engen Rust CLI bootstrap.
//!
//! The CLI intentionally exposes no transaction signing, order construction for live
//! execution, transaction broadcast, private-key, or seed-phrase capability.

use std::collections::BTreeMap;
use std::error::Error;
use std::fs;
use std::io;
use std::path::PathBuf;
use std::str::FromStr;
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use bigdecimal::BigDecimal;
use chrono::Utc;
use engen_engine::config::Config;
use engen_engine::monitor_service::MonitorService;
use engen_engine::paper_copy_runner::{
    queue_paper_orders_at_with_policy_and_commit_lease, AllowedSides, CopySettings,
};
use engen_engine::paper_simulator::PaperSimulator;
use engen_engine::profile_store::{Profile, ProfileStore};
use engen_engine::signature_store::SignatureStore;
use engen_engine::solana_public::{RpcConfig, SolanaRpcClient, DEFAULT_RPC_URL};
use engen_engine::solana_validation::{is_valid_solana_address, is_valid_transaction_signature};
use engen_engine::transaction_analysis::classify_transaction;
use engen_engine::transaction_monitor::monitor_wallet;
use serde_json::{json, Value};

const DEFAULT_SCAN_LIMIT: usize = 25;
const MAX_SCAN_LIMIT: usize = 1_000;

#[derive(Debug, PartialEq, Eq)]
struct ScanOptions {
    wallet: String,
    signature_db: PathBuf,
    limit: usize,
}

#[derive(Debug, PartialEq, Eq)]
struct PaperQueueOptions {
    profile_id: String,
    wallet: String,
    database: PathBuf,
    limit: usize,
    initial_usd: String,
}

const DEFAULT_PAPER_QUEUE_LIMIT: usize = 25;
const MAX_PAPER_QUEUE_LIMIT: usize = 50;
const DEFAULT_INITIAL_PAPER_USD: &str = "100";
const PAPER_MONITOR_INTERVAL_SECONDS: u64 = 30;
const PAPER_QUEUE_WAIT_TIMEOUT_SECONDS: u64 = 600;

fn invalid_input(message: impl Into<String>) -> Box<dyn Error> {
    Box::new(io::Error::new(io::ErrorKind::InvalidInput, message.into()))
}

fn help_text() -> &'static str {
    "Engen Rust CLI — read-only / paper-only\n\
\n\
USAGE:\n\
  engen-engine --help\n\
  engen-engine version\n\
  engen-engine check-config\n\
  engen-engine validate-wallet <PUBLIC_ADDRESS>\n\
  engen-engine validate-signature <TRANSACTION_SIGNATURE>\n\
  engen-engine classify-transaction <PUBLIC_WALLET> <TRANSACTION_JSON_FILE>\n\
  engen-engine scan-wallet-once --wallet <PUBLIC_ADDRESS> --signature-db <EXPLICIT_DB_PATH> [--limit <1..1000>]\n\
  engen-engine paper-queue-once --profile-id <ID> --wallet <PUBLIC_ADDRESS> --database <EXPLICIT_DB_PATH> [--limit <1..50>] [--initial-usd <DECIMAL>]\n\
\n\
ENVIRONMENT:\n\
  ENGEN_RPC_URL                       Optional read-only HTTPS Solana RPC endpoint\n\
  ENGEN_RPC_TIMEOUT_SECONDS           Request timeout (default 10)\n\
  ENGEN_RPC_RETRIES                   Bounded retries (default 2, max 5)\n\
  ENGEN_RPC_BACKOFF_SECONDS           Retry backoff (default 0.5)\n\
  ENGEN_RPC_MIN_INTERVAL_SECONDS      Request pacing (default 0.1)\n\
  ENGINE_MODE                         Must be read_only\n\
  LIVE_TRADING_ENABLED                Must be absent or false\n\
\n\
SAFETY:\n\
  No transaction signing, private-key/seed handling, or transaction broadcasting exists.\n\
  scan-wallet-once requires an explicit SQLite path; it never guesses or opens data/ databases.\n\
  paper-queue-once requires one explicit shared SQLite path, an active profile, and an associated public source wallet.\n\
  paper-queue-once uses only the free public Solana RPC endpoint; custom endpoints are rejected.\n\
  paper-queue-once queues only eligible Fresh-lane signals; History never creates paper orders, and fills are not attempted by this command.\n\
  A blank paper ledger may receive the requested virtual USD starting balance; existing balances and order/fill evidence are preserved.\n\
  The first scan initializes a public-wallet baseline and normally returns no transactions.\n\
"
}

fn parse_scan_options(args: &[String]) -> Result<ScanOptions, Box<dyn Error>> {
    let mut wallet = None;
    let mut signature_db = None;
    let mut limit = DEFAULT_SCAN_LIMIT;
    let mut index = 0;

    while index < args.len() {
        let flag = args[index].as_str();
        let value = args
            .get(index + 1)
            .ok_or_else(|| invalid_input(format!("Missing value for {flag}.")))?;
        match flag {
            "--wallet" => wallet = Some(value.trim().to_string()),
            "--signature-db" => {
                let path = PathBuf::from(value);
                if path.as_os_str().is_empty() {
                    return Err(invalid_input(
                        "The explicit signature database path is required.",
                    ));
                }
                signature_db = Some(path);
            }
            "--limit" => {
                limit = value.parse::<usize>().map_err(|_| {
                    invalid_input("The scan limit must be an integer between 1 and 1000.")
                })?;
                if !(1..=MAX_SCAN_LIMIT).contains(&limit) {
                    return Err(invalid_input(
                        "The scan limit must be an integer between 1 and 1000.",
                    ));
                }
            }
            _ => return Err(invalid_input(format!("Unknown scan option: {flag}."))),
        }
        index += 2;
    }

    let wallet = wallet.ok_or_else(|| invalid_input("--wallet is required."))?;
    if !is_valid_solana_address(&wallet) {
        return Err(invalid_input("Invalid Solana public wallet address."));
    }
    let signature_db = signature_db.ok_or_else(|| {
        invalid_input("--signature-db is required; no default data path is used.")
    })?;

    Ok(ScanOptions {
        wallet,
        signature_db,
        limit,
    })
}

fn parse_paper_queue_options(args: &[String]) -> Result<PaperQueueOptions, Box<dyn Error>> {
    let mut profile_id = None;
    let mut wallet = None;
    let mut database = None;
    let mut limit = DEFAULT_PAPER_QUEUE_LIMIT;
    let mut initial_usd = DEFAULT_INITIAL_PAPER_USD.to_string();
    let mut index = 0;

    while index < args.len() {
        let flag = args[index].as_str();
        let value = args
            .get(index + 1)
            .ok_or_else(|| invalid_input(format!("Missing value for {flag}.")))?;
        match flag {
            "--profile-id" => profile_id = Some(value.trim().to_string()),
            "--wallet" => wallet = Some(value.trim().to_string()),
            "--database" => {
                let path = PathBuf::from(value);
                if value.trim().is_empty() || path.as_os_str().is_empty() {
                    return Err(invalid_input(
                        "An explicit shared SQLite database path is required.",
                    ));
                }
                database = Some(path);
            }
            "--limit" => {
                limit = value.parse::<usize>().map_err(|_| {
                    invalid_input("The paper queue limit must be an integer between 1 and 50.")
                })?;
                if !(1..=MAX_PAPER_QUEUE_LIMIT).contains(&limit) {
                    return Err(invalid_input(
                        "The paper queue limit must be an integer between 1 and 50.",
                    ));
                }
            }
            "--initial-usd" => {
                let parsed = BigDecimal::from_str(value.trim()).map_err(|_| {
                    invalid_input("--initial-usd must be a positive decimal amount.")
                })?;
                if parsed <= BigDecimal::from(0) {
                    return Err(invalid_input("--initial-usd must be greater than zero."));
                }
                initial_usd = parsed.normalized().to_plain_string();
            }
            _ => {
                return Err(invalid_input(format!(
                    "Unknown paper-queue option: {flag}."
                )))
            }
        }
        index += 2;
    }

    let profile_id = profile_id.ok_or_else(|| invalid_input("--profile-id is required."))?;
    if profile_id.is_empty()
        || profile_id.len() > 128
        || profile_id.chars().any(char::is_whitespace)
    {
        return Err(invalid_input("Invalid profile ID."));
    }
    let wallet = wallet.ok_or_else(|| invalid_input("--wallet is required."))?;
    if !is_valid_solana_address(&wallet) {
        return Err(invalid_input("Invalid Solana public wallet address."));
    }
    let database = database.ok_or_else(|| {
        invalid_input("--database is required; no default or data/ path is used.")
    })?;

    Ok(PaperQueueOptions {
        profile_id,
        wallet,
        database,
        limit,
        initial_usd,
    })
}

fn paper_queue_rpc_endpoint(configured: Option<&str>) -> Result<String, Box<dyn Error>> {
    match configured {
        None => Ok(DEFAULT_RPC_URL.to_string()),
        Some(endpoint) if endpoint == DEFAULT_RPC_URL => Ok(endpoint.to_string()),
        Some(_) => Err(invalid_input(
            "paper-queue-once permits only the free public Solana RPC endpoint; custom RPC endpoints are disabled in the zero-cost runtime.",
        )),
    }
}

fn load_active_profile_for_wallet(
    store: &ProfileStore,
    profile_id: &str,
    wallet: &str,
) -> Result<Profile, Box<dyn Error>> {
    if !is_valid_solana_address(wallet) {
        return Err(invalid_input("Invalid Solana public wallet address."));
    }
    let profile = store
        .get_profile(profile_id)?
        .ok_or_else(|| invalid_input("The requested profile does not exist."))?;
    if profile.status != "active" {
        return Err(invalid_input("The requested profile is not active."));
    }
    if !profile.source_wallets.iter().any(|source| source == wallet) {
        return Err(invalid_input(
            "The public wallet is not associated with the requested profile.",
        ));
    }
    Ok(profile)
}

fn run_scan(options: ScanOptions) -> Result<(), Box<dyn Error>> {
    let config = Config::from_process_env()?;
    let endpoint = config
        .rpc_url
        .clone()
        .ok_or_else(|| invalid_input("ENGEN_RPC_URL is required for scan-wallet-once."))?;

    let client = SolanaRpcClient::new(RpcConfig {
        endpoint,
        timeout: Duration::from_secs_f64(config.rpc_timeout_seconds),
        retries: config.rpc_retries,
        backoff: Duration::from_secs_f64(config.rpc_backoff_seconds),
        min_interval: Duration::from_secs_f64(config.rpc_min_interval_seconds),
    })?;

    let store = SignatureStore::open(&options.signature_db)?;
    let results = monitor_wallet(&client, &store, &options.wallet, options.limit, false, None)?;

    let transaction_count = results.len();
    let output = json!({
        "engine_mode": "read_only",
        "monitoring": "one_shot",
        "wallet": options.wallet,
        "signature_database": options.signature_db,
        "scan_limit": options.limit,
        "transactions": results,
        "transaction_count": transaction_count,
        "paper_execution_enabled": false,
        "live_trading_enabled": false,
        "transaction_broadcast": false
    });
    println!("{}", serde_json::to_string_pretty(&output)?);
    Ok(())
}

fn run_paper_queue_once(options: PaperQueueOptions) -> Result<(), Box<dyn Error>> {
    let config = Config::from_process_env()?;
    let endpoint = paper_queue_rpc_endpoint(config.rpc_url.as_deref())?;
    let client = Arc::new(SolanaRpcClient::new(RpcConfig {
        endpoint,
        timeout: Duration::from_secs_f64(config.rpc_timeout_seconds),
        retries: config.rpc_retries,
        backoff: Duration::from_secs_f64(config.rpc_backoff_seconds),
        min_interval: Duration::from_secs_f64(config.rpc_min_interval_seconds),
    })?);

    // All three stores deliberately share the one explicit SQLite path so the
    // paper simulator can fence order commits with the monitor lease atomically.
    let profile_store = ProfileStore::open(&options.database)?;
    let profile =
        load_active_profile_for_wallet(&profile_store, &options.profile_id, &options.wallet)?;
    let signature_store = Arc::new(SignatureStore::open(&options.database)?);

    let mut simulator = PaperSimulator::open(&options.database, &BTreeMap::new())?;
    let initial_balance_action = if simulator.balances().is_empty()
        && simulator.orders().is_empty()
        && simulator.fills().is_empty()
    {
        simulator.set_initial_virtual_balance(&options.initial_usd, "USD")?;
        "initialized"
    } else {
        if !simulator.balances().contains_key("USD") {
            return Err(invalid_input(
                "Existing paper ledger has no USD balance; refusing to seed or reset it implicitly.",
            ));
        }
        "preserved"
    };
    let starting_balance = simulator
        .balances()
        .get("USD")
        .map(ToString::to_string)
        .ok_or_else(|| invalid_input("A persistent USD paper balance is required."))?;
    simulator.assert_paper_only()?;

    let copy_settings = CopySettings::from_json(Some(&profile.settings))
        .map_err(|_| invalid_input("Profile paper-copy settings are invalid."))?;
    let allowed_sides = AllowedSides::parse(
        profile
            .settings
            .get("allowed_sides")
            .and_then(Value::as_str)
            .unwrap_or("BOTH"),
    )
    .map_err(|_| invalid_input("Profile allowed_sides setting is invalid."))?;
    let execution_policy = config.paper_execution_policy();
    let simulator = Arc::new(Mutex::new(simulator));

    let (report_tx, report_rx) = mpsc::channel::<Value>();
    let scan_store = Arc::clone(&signature_store);
    let scan_client = Arc::clone(&client);
    let scan_simulator = Arc::clone(&simulator);
    let profile_id = profile.profile_id.clone();
    let starting_balance_for_scan = starting_balance.clone();
    let scan_limit = options.limit;

    let service = MonitorService::new_with_lease_store_and_commit_context(
        PAPER_MONITOR_INTERVAL_SECONDS,
        format!("profile:{}", profile.profile_id),
        Arc::clone(&signature_store),
        move |wallet, lease| {
            let results =
                monitor_wallet(&scan_client, &scan_store, wallet, scan_limit, false, None)
                    .map_err(|_| {
                        "Read-only wallet scan failed; paper queue was not reported as successful."
                            .to_string()
                    })?;

            let queued = {
                let mut simulator = scan_simulator
                    .lock()
                    .map_err(|_| "Paper ledger is unavailable.".to_string())?;
                queue_paper_orders_at_with_policy_and_commit_lease(
                    wallet,
                    &results,
                    &mut simulator,
                    allowed_sides,
                    &copy_settings,
                    None,
                    &execution_policy,
                    Utc::now().timestamp(),
                    lease,
                )
                .map_err(|_| {
                    "Paper order queue failed closed; no live transaction was sent.".to_string()
                })?
            };

            let report = json!({
                "engine_mode":"read_only",
                "monitoring":"one_shot",
                "profile_id":profile_id.clone(),
                "wallet":wallet,
                "transactions_observed":results.len(),
                "queued_orders":queued,
                "initial_virtual_balance_usd":starting_balance_for_scan.clone(),
                "initial_balance_action":initial_balance_action,
                "paper_fill_execution":"not_attempted",
                "queue_policy":"fresh_lane_only",
                "history_lane_order_creation":false,
                "source_max_age_seconds":60,
                "future_timestamp_tolerance_seconds":5,
                "live_trading_enabled":false,
                "signing_available":false,
                "broadcast_available":false
            });
            report_tx
                .send(report)
                .map_err(|_| "Paper queue report receiver is unavailable.".to_string())?;
            Ok(results)
        },
    )?;

    service.start(&[options.wallet.clone()])?;
    let deadline = Instant::now() + Duration::from_secs(PAPER_QUEUE_WAIT_TIMEOUT_SECONDS);
    let final_state = loop {
        let status = service.status()?;
        let state = status
            .get("wallets")
            .and_then(Value::as_array)
            .and_then(|wallets| {
                wallets.iter().find(|entry| {
                    entry.get("address").and_then(Value::as_str) == Some(options.wallet.as_str())
                })
            })
            .and_then(|entry| entry.get("state"))
            .and_then(Value::as_str)
            .unwrap_or("unknown");

        match state {
            "connected" => break "connected",
            "busy" => break "busy",
            "error" => break "error",
            _ if Instant::now() >= deadline => break "timeout",
            _ => thread::sleep(Duration::from_millis(25)),
        }
    };

    let stopped = service.stop_and_wait(Duration::from_secs(15))?;
    if stopped.get("worker_stopped").and_then(Value::as_bool) != Some(true) {
        return Err(invalid_input(
            "Monitor worker did not stop within the shutdown bound.",
        ));
    }
    if final_state != "connected" {
        let message = match final_state {
            "busy" => "Another process owns this profile/wallet lease; no scan was started.",
            "error" => "Monitor scan failed or lost its lease; no successful result is reported.",
            _ => "Monitor scan did not complete before the bounded wait expired.",
        };
        return Err(invalid_input(message));
    }

    let report = report_rx
        .recv_timeout(Duration::from_secs(1))
        .map_err(|_| invalid_input("The completed paper queue report is unavailable."))?;
    println!("{}", serde_json::to_string_pretty(&report)?);
    Ok(())
}

fn run_classification(args: &[String]) -> Result<(), Box<dyn Error>> {
    if args.len() != 2 {
        return Err(invalid_input(
            "classify-transaction requires a wallet address and one transaction JSON file.",
        ));
    }
    let wallet = args[0].trim();
    if !is_valid_solana_address(wallet) {
        return Err(invalid_input("Invalid Solana public wallet address."));
    }
    let payload = fs::read_to_string(&args[1])?;
    let transaction: Value = serde_json::from_str(&payload)?;
    let classification = classify_transaction(&transaction, wallet, None);
    println!("{}", serde_json::to_string_pretty(&classification)?);
    Ok(())
}

fn run(args: Vec<String>) -> Result<(), Box<dyn Error>> {
    let Some(command) = args.first().map(String::as_str) else {
        println!("{}", help_text());
        return Ok(());
    };

    match command {
        "--help" | "-h" | "help" => {
            println!("{}", help_text());
            Ok(())
        }
        "version" | "--version" => {
            println!("engen-engine {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        "check-config" => {
            let config = Config::from_process_env()?;
            let output = json!({
                "engine_mode": config.engine_mode,
                "log_level": format!("{:?}", config.log_level),
                "rpc_configured": config.rpc_url.is_some(),
                "rpc_timeout_seconds": config.rpc_timeout_seconds,
                "rpc_retries": config.rpc_retries,
                "paper_trading_fee_bps": config.paper_trading_fee_bps,
                "paper_network_fee_usd": config.paper_network_fee_usd,
                "paper_priority_fee_usd": config.paper_priority_fee_usd,
                "paper_fee_currency": "USD",
                "live_trading_enabled": false,
                "signing_available": false,
                "broadcast_available": false
            });
            println!("{}", serde_json::to_string_pretty(&output)?);
            Ok(())
        }
        "validate-wallet" => {
            if args.len() != 2 {
                return Err(invalid_input(
                    "validate-wallet requires one public address.",
                ));
            }
            if !is_valid_solana_address(&args[1]) {
                return Err(invalid_input("Invalid Solana public wallet address."));
            }
            println!("{}", json!({"valid":true,"kind":"public_solana_address"}));
            Ok(())
        }
        "validate-signature" => {
            if args.len() != 2 {
                return Err(invalid_input(
                    "validate-signature requires one transaction signature.",
                ));
            }
            if !is_valid_transaction_signature(&args[1]) {
                return Err(invalid_input("Invalid Solana transaction signature."));
            }
            println!(
                "{}",
                json!({"valid":true,"kind":"solana_transaction_signature"})
            );
            Ok(())
        }
        "classify-transaction" => run_classification(&args[1..]),
        "scan-wallet-once" => run_scan(parse_scan_options(&args[1..])?),
        "paper-queue-once" => run_paper_queue_once(parse_paper_queue_options(&args[1..])?),
        _ => Err(invalid_input(format!(
            "Unknown command: {command}. Use --help to see supported commands."
        ))),
    }
}

fn main() {
    if let Err(error) = run(std::env::args().skip(1).collect()) {
        eprintln!("engen: {error}");
        std::process::exit(2);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scan_requires_explicit_database_and_valid_wallet() {
        let wallet = "11111111111111111111111111111111".to_string();
        let options = parse_scan_options(&[
            "--wallet".to_string(),
            wallet.clone(),
            "--signature-db".to_string(),
            "temporary/signatures.db".to_string(),
        ])
        .unwrap();
        assert_eq!(
            options,
            ScanOptions {
                wallet,
                signature_db: PathBuf::from("temporary/signatures.db"),
                limit: DEFAULT_SCAN_LIMIT
            }
        );
    }

    #[test]
    fn scan_rejects_implicit_database_path_and_invalid_limits() {
        let wallet = "11111111111111111111111111111111".to_string();
        assert!(parse_scan_options(&["--wallet".into(), wallet.clone()]).is_err());
        assert!(parse_scan_options(&[
            "--wallet".into(),
            wallet.clone(),
            "--signature-db".into(),
            "temporary/signatures.db".into(),
            "--limit".into(),
            "1001".into()
        ])
        .is_err());
        assert!(parse_scan_options(&[
            "--wallet".into(),
            "not-a-wallet".into(),
            "--signature-db".into(),
            "temporary/signatures.db".into()
        ])
        .is_err());
    }

    #[test]
    fn paper_queue_requires_explicit_profile_wallet_and_database() {
        let args = vec![
            "--profile-id".to_string(),
            "profile-test".to_string(),
            "--wallet".to_string(),
            "11111111111111111111111111111111".to_string(),
            "--database".to_string(),
            "temporary/engen-paper.db".to_string(),
        ];
        let options = parse_paper_queue_options(&args).unwrap();
        assert_eq!(
            options,
            PaperQueueOptions {
                profile_id: "profile-test".to_string(),
                wallet: "11111111111111111111111111111111".to_string(),
                database: PathBuf::from("temporary/engen-paper.db"),
                limit: DEFAULT_PAPER_QUEUE_LIMIT,
                initial_usd: "100".to_string(),
            }
        );
        assert!(parse_paper_queue_options(&args[..4]).is_err());
    }

    #[test]
    fn paper_queue_rejects_invalid_limit_and_nonpositive_virtual_deposit() {
        let base = vec![
            "--profile-id".to_string(),
            "profile-test".to_string(),
            "--wallet".to_string(),
            "11111111111111111111111111111111".to_string(),
            "--database".to_string(),
            "temporary/engen-paper.db".to_string(),
        ];
        let mut too_many = base.clone();
        too_many.extend(["--limit".to_string(), "51".to_string()]);
        assert!(parse_paper_queue_options(&too_many).is_err());

        let mut zero_deposit = base;
        zero_deposit.extend(["--initial-usd".to_string(), "0".to_string()]);
        assert!(parse_paper_queue_options(&zero_deposit).is_err());
    }

    #[test]
    fn paper_queue_uses_only_the_free_public_rpc_endpoint() {
        assert_eq!(
            paper_queue_rpc_endpoint(None).unwrap(),
            DEFAULT_RPC_URL.to_string()
        );
        assert_eq!(
            paper_queue_rpc_endpoint(Some(DEFAULT_RPC_URL)).unwrap(),
            DEFAULT_RPC_URL.to_string()
        );
        assert!(paper_queue_rpc_endpoint(Some("https://paid-provider.example/rpc")).is_err());
    }

    #[test]
    fn paper_queue_requires_an_active_profile_and_associated_public_wallet() {
        let directory = tempfile::tempdir().unwrap();
        let database = directory.path().join("profile-paper-queue.db");
        let store = ProfileStore::open(&database).unwrap();
        let profile_id = store
            .create_profile(
                "Paper queue test",
                None,
                Some(json!({"allowed_sides":"BUY"})),
            )
            .unwrap();
        let wallet = "11111111111111111111111111111111";

        assert!(load_active_profile_for_wallet(&store, &profile_id, wallet).is_err());
        store
            .update_profile(&profile_id, None, None, Some("active"))
            .unwrap();
        assert!(load_active_profile_for_wallet(&store, &profile_id, wallet).is_err());

        store.associate_source_wallet(&profile_id, wallet).unwrap();
        let profile = load_active_profile_for_wallet(&store, &profile_id, wallet).unwrap();
        assert_eq!(profile.profile_id, profile_id);
        assert_eq!(profile.source_wallets, vec![wallet.to_string()]);
    }

    #[test]
    fn config_status_does_not_expose_rpc_endpoint_or_enable_live_capabilities() {
        let environment = std::collections::BTreeMap::<String, String>::new();
        let config = Config::from_map(&environment).unwrap();
        assert_eq!(config.engine_mode, "read_only");
        assert!(!config.live_trading_enabled);
    }
}
