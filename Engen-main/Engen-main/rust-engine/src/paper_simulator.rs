//! Persistent, deterministic paper-only order simulation.
//!
//! Orders, virtual balances and fills are stored in the existing SQLite schema.
//! There is no signer, private-key input, transaction builder, or broadcast API.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::str::FromStr;

use bigdecimal::rounding::RoundingMode;
use bigdecimal::BigDecimal;
use num_traits::Zero;
use rusqlite::{params, Connection, OptionalExtension, Transaction, TransactionBehavior};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use thiserror::Error;
use uuid::Uuid;

use crate::pnl::{decimal_value, AverageCostLedger, MarketPrice, PnlError};
use crate::safety::block_live_execution;
use crate::signature_store::SignatureStore;
use crate::source_freshness::source_block_time_ok;

const PAPER_COMMIT_LEASE_SECONDS: i64 = 90;

#[derive(Debug, Error)]
pub enum PaperSimulatorError {
    #[error("SQLite operation failed.")]
    Database(#[from] rusqlite::Error),
    #[error("JSON serialization or parsing failed.")]
    Json(#[from] serde_json::Error),
    #[error("Accounting calculation failed.")]
    Pnl(#[from] PnlError),
    #[error("Invalid paper-simulation input: {0}")]
    InvalidInput(String),
    #[error("Order was not found.")]
    OrderNotFound,
    #[error("Paper balance changed in another simulator instance; reload before retrying.")]
    ConcurrentStateConflict,
    #[error("Persistent automatic paper-copy writes require a live monitor lease.")]
    CommitLeaseRequired,
    #[error("Paper simulator and monitor lease store must share the same SQLite database.")]
    CommitLeaseDatabaseMismatch,
    #[error("Monitor lease is missing, expired, or owned by another worker.")]
    MonitorLeaseLost,
    #[error("Monitor lease scope does not match the source wallet and profile.")]
    CommitLeaseScopeMismatch,
    #[error("Source transaction is stale at the paper persistence boundary.")]
    SourceStale,
}

#[derive(Debug, Clone)]
pub struct PaperCommitLease {
    database_path: PathBuf,
    scope: String,
    owner: String,
}

impl PaperCommitLease {
    pub fn new(
        store: &SignatureStore,
        scope: &str,
        owner: &str,
    ) -> Result<Self, PaperSimulatorError> {
        if scope.trim().is_empty()
            || scope.len() > 512
            || owner.trim().is_empty()
            || owner.len() > 128
        {
            return Err(PaperSimulatorError::InvalidInput(
                "Paper commit lease scope or owner is invalid.".to_string(),
            ));
        }
        let database_path = std::fs::canonicalize(store.path())
            .map_err(|_| PaperSimulatorError::CommitLeaseDatabaseMismatch)?;
        Ok(Self {
            database_path,
            scope: scope.to_string(),
            owner: owner.to_string(),
        })
    }

    pub fn scope(&self) -> &str {
        &self.scope
    }
}
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PaperOrder {
    pub order_id: String,
    pub signal_id: String,
    pub side: String,
    pub asset_mint: String,
    pub quantity: String,
    pub quote_mint: String,
    pub status: String,
    pub reason: Option<String>,
    pub created_at: String,
    pub details: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PaperFill {
    pub fill_id: String,
    pub order_id: String,
    pub side: String,
    pub asset_mint: String,
    pub quantity: String,
    pub quote_mint: String,
    pub reference_price: String,
    pub execution_price: String,
    pub gross_quote: String,
    pub fee: String,
    /// Fixed base-network fee estimate charged in the paper quote currency.
    pub base_network_fee: String,
    /// Configured priority-fee estimate charged in the paper quote currency.
    pub priority_fee: String,
    /// Sum of base_network_fee and priority_fee (kept for existing P&L consumers).
    pub network_cost: String,
    pub net_quote: String,
    pub currency: String,
    pub price_source: String,
    pub price_timestamp: String,
    pub price_age_seconds: u64,
    pub slippage_bps: u16,
    pub created_at: String,
}

#[derive(Debug, Clone)]
pub struct ExecutionPolicy {
    pub max_price_age_seconds: u64,
    pub slippage_bps: u16,
    pub fee_bps: u16,
    /// Base network-fee estimate in USD per paper fill.
    pub network_cost: String,
    /// Priority-fee estimate in USD per paper fill; this is an explicit
    /// simulation input, not a live Solana priority-fee quote.
    pub priority_fee_usd: String,
    pub min_liquidity_usd: String,
    pub min_order_value_usd: String,
    pub min_order_quantity: String,
    pub max_liquidity_age_seconds: u64,
    pub require_liquidity: bool,
}

impl Default for ExecutionPolicy {
    fn default() -> Self {
        Self {
            max_price_age_seconds: 60,
            slippage_bps: 50,
            fee_bps: 10,
            network_cost: "0".to_string(),
            priority_fee_usd: "0".to_string(),
            min_liquidity_usd: "10000".to_string(),
            min_order_value_usd: "1".to_string(),
            min_order_quantity: "0.000000000000000001".to_string(),
            max_liquidity_age_seconds: 60,
            require_liquidity: true,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PaperPnlSummary {
    pub cost_basis_method: String,
    pub currency: String,
    pub realized_by_mint: BTreeMap<String, Value>,
    /// Total realized P&L across all completed sales.
    pub realized_pnl: Option<String>,
    /// Cost basis allocated to sold units; the realized ROI denominator.
    pub realized_cost_basis: Option<String>,
    /// Weighted realized return: realized P&L / sold-unit cost basis × 100.
    pub realized_roi_pct: Option<String>,
    pub realized_status: String,
    /// Per-token mark-to-market detail, including price provenance and availability status.
    pub unrealized_by_mint: BTreeMap<String, Value>,
    /// Portfolio-level totals are null unless the relevant inputs are complete.
    pub unrealized_pnl: Option<String>,
    pub unrealized_market_value: Option<String>,
    pub unrealized_cost_basis: Option<String>,
    /// Weighted unrealized return: open-position P&L / remaining basis × 100.
    pub unrealized_roi_pct: Option<String>,
    pub unrealized_status: String,
    pub unrealized_note: String,
}

/// Inputs for creating one idempotent paper order.
#[derive(Debug, Clone)]
pub struct CreateOrderRequest<'a> {
    pub signal_id: &'a str,
    pub side: &'a str,
    pub asset_mint: &'a str,
    pub quantity: &'a str,
    pub quote_mint: &'a str,
    pub created_at: &'a str,
    pub details: Option<Value>,
}

#[derive(Debug, Clone)]
struct BalanceReservation {
    mint: String,
    amount: BigDecimal,
}

pub struct PaperSimulator {
    db_path: Option<PathBuf>,
    balances: BTreeMap<String, BigDecimal>,
    reservations: BTreeMap<String, BalanceReservation>,
    orders: BTreeMap<String, PaperOrder>,
    fills: Vec<PaperFill>,
    processed_signals: BTreeSet<String>,
    initial_balance: Option<String>,
    initial_balance_mint: Option<String>,
}

impl PaperSimulator {
    pub fn in_memory(
        initial_balances: &BTreeMap<String, String>,
    ) -> Result<Self, PaperSimulatorError> {
        Self::build(None, initial_balances)
    }

    pub fn open(
        path: impl AsRef<Path>,
        initial_balances: &BTreeMap<String, String>,
    ) -> Result<Self, PaperSimulatorError> {
        Self::build(Some(path.as_ref().to_path_buf()), initial_balances)
    }

    fn build(
        db_path: Option<PathBuf>,
        initial_balances: &BTreeMap<String, String>,
    ) -> Result<Self, PaperSimulatorError> {
        let mut balances = BTreeMap::new();
        for (mint, amount) in initial_balances {
            if mint.trim().is_empty() {
                return Err(PaperSimulatorError::InvalidInput(
                    "Balance token mint is required.".to_string(),
                ));
            }
            balances.insert(
                mint.clone(),
                decimal_value(amount, "Initial balance", true)?,
            );
        }

        let mut simulator = Self {
            db_path,
            balances,
            reservations: BTreeMap::new(),
            orders: BTreeMap::new(),
            fills: Vec::new(),
            processed_signals: BTreeSet::new(),
            initial_balance: None,
            initial_balance_mint: None,
        };
        if simulator.db_path.is_some() {
            simulator.initialize_and_load()?;
        }
        Ok(simulator)
    }

    fn connect(&self) -> Result<Connection, PaperSimulatorError> {
        let path = self.db_path.as_ref().ok_or_else(|| {
            PaperSimulatorError::InvalidInput("In-memory simulator has no database.".to_string())
        })?;
        let connection = Connection::open(path)?;
        connection.busy_timeout(std::time::Duration::from_secs(10))?;
        connection.execute_batch("PRAGMA foreign_keys=ON; PRAGMA busy_timeout=10000;")?;
        Ok(connection)
    }

    fn validate_commit_lease_in_transaction(
        &self,
        transaction: &Transaction<'_>,
        order: &PaperOrder,
        commit_lease: Option<&PaperCommitLease>,
    ) -> Result<(), PaperSimulatorError> {
        let automatic_copy =
            order.details.get("origin").and_then(Value::as_str) == Some("AUTOMATIC_WALLET_COPY");
        if self.db_path.is_none() {
            return if commit_lease.is_some() {
                Err(PaperSimulatorError::CommitLeaseDatabaseMismatch)
            } else {
                Ok(())
            };
        }
        if automatic_copy && commit_lease.is_none() {
            return Err(PaperSimulatorError::CommitLeaseRequired);
        }
        let Some(lease) = commit_lease else {
            return Ok(());
        };

        let paper_path = self
            .db_path
            .as_ref()
            .ok_or(PaperSimulatorError::CommitLeaseDatabaseMismatch)?;
        let paper_path = std::fs::canonicalize(paper_path)
            .map_err(|_| PaperSimulatorError::CommitLeaseDatabaseMismatch)?;
        if paper_path.as_path() != lease.database_path.as_path() {
            return Err(PaperSimulatorError::CommitLeaseDatabaseMismatch);
        }

        if automatic_copy {
            let source_wallet = order
                .details
                .get("source_wallet")
                .and_then(Value::as_str)
                .filter(|wallet| crate::solana_validation::is_valid_solana_address(wallet))
                .ok_or(PaperSimulatorError::CommitLeaseScopeMismatch)?;
            let recorded_scope = order
                .details
                .get("monitor_lease_scope")
                .and_then(Value::as_str)
                .ok_or(PaperSimulatorError::CommitLeaseScopeMismatch)?;
            if recorded_scope != lease.scope()
                || !lease.scope().ends_with(&format!(":wallet:{source_wallet}"))
            {
                return Err(PaperSimulatorError::CommitLeaseScopeMismatch);
            }
        }

        let renewed = transaction.execute(
            "UPDATE monitor_leases
             SET expires_at=CAST(strftime('%s','now') AS INTEGER)+?3,
                 updated_at=CURRENT_TIMESTAMP
             WHERE scope=?1 AND owner=?2
               AND expires_at>CAST(strftime('%s','now') AS INTEGER)",
            params![
                lease.scope(),
                lease.owner.as_str(),
                PAPER_COMMIT_LEASE_SECONDS
            ],
        )?;
        if renewed != 1 {
            return Err(PaperSimulatorError::MonitorLeaseLost);
        }

        if automatic_copy {
            let now_epoch: i64 = transaction.query_row(
                "SELECT CAST(strftime('%s','now') AS INTEGER)",
                [],
                |row| row.get(0),
            )?;
            let block_time = order
                .details
                .get("source_block_time")
                .and_then(Value::as_i64);
            if !source_block_time_ok(block_time, now_epoch) {
                return Err(PaperSimulatorError::SourceStale);
            }
        }
        Ok(())
    }

    fn initialize_and_load(&mut self) -> Result<(), PaperSimulatorError> {
        if let Some(path) = &self.db_path {
            if let Some(parent) = path.parent() {
                if !parent.as_os_str().is_empty() {
                    std::fs::create_dir_all(parent).map_err(|_| {
                        PaperSimulatorError::InvalidInput(
                            "Unable to create paper database directory.".to_string(),
                        )
                    })?;
                }
            }
        }
        let mut connection = self.connect()?;
        let transaction = connection.transaction()?;
        transaction.execute_batch(
            "
            CREATE TABLE IF NOT EXISTS simulator_meta(
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS simulator_balances(
                mint TEXT PRIMARY KEY, amount TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS simulated_orders(
                order_id TEXT PRIMARY KEY,
                signal_id TEXT NOT NULL UNIQUE,
                side TEXT NOT NULL,
                asset_mint TEXT NOT NULL,
                quantity TEXT NOT NULL,
                quote_mint TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL,
                details_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS simulator_reservations(
                order_id TEXT PRIMARY KEY REFERENCES simulated_orders(order_id) ON DELETE CASCADE,
                mint TEXT NOT NULL,
                amount TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS simulated_fills(
                fill_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL UNIQUE REFERENCES simulated_orders(order_id),
                asset_mint TEXT NOT NULL,
                quantity TEXT NOT NULL,
                reference_price TEXT NOT NULL,
                execution_price TEXT NOT NULL,
                gross_quote TEXT NOT NULL,
                fee TEXT NOT NULL,
                base_network_fee TEXT NOT NULL DEFAULT '0',
                priority_fee TEXT NOT NULL DEFAULT '0',
                network_cost TEXT NOT NULL,
                net_quote TEXT NOT NULL,
                currency TEXT NOT NULL,
                price_source TEXT NOT NULL,
                price_timestamp TEXT NOT NULL,
                price_age_seconds INTEGER NOT NULL,
                slippage_bps INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            ",
        )?;

        // Additive migration keeps existing paper-fill databases readable.
        let has_base_network_fee: bool = transaction.query_row(
            "SELECT EXISTS(
                SELECT 1 FROM pragma_table_info('simulated_fills')
                WHERE name='base_network_fee'
            )",
            [],
            |row| row.get(0),
        )?;
        if !has_base_network_fee {
            transaction.execute_batch(
                "ALTER TABLE simulated_fills
                 ADD COLUMN base_network_fee TEXT NOT NULL DEFAULT '0'",
            )?;
        }
        let has_priority_fee: bool = transaction.query_row(
            "SELECT EXISTS(
                SELECT 1 FROM pragma_table_info('simulated_fills')
                WHERE name='priority_fee'
            )",
            [],
            |row| row.get(0),
        )?;
        if !has_priority_fee {
            transaction.execute_batch(
                "ALTER TABLE simulated_fills
                 ADD COLUMN priority_fee TEXT NOT NULL DEFAULT '0'",
            )?;
        }

        let initialized: Option<String> = transaction
            .query_row(
                "SELECT value FROM simulator_meta WHERE key='initialized'",
                [],
                |row| row.get(0),
            )
            .optional()?;

        if initialized.is_none() {
            for (mint, amount) in &self.balances {
                transaction.execute(
                    "INSERT INTO simulator_balances(mint,amount) VALUES(?1,?2)",
                    params![mint, amount.to_string()],
                )?;
            }
            transaction.execute(
                "INSERT INTO simulator_meta(key,value) VALUES('initialized','1')",
                [],
            )?;
        } else {
            self.balances.clear();
            let mut statement =
                transaction.prepare("SELECT mint,amount FROM simulator_balances ORDER BY mint")?;
            let rows = statement.query_map([], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
            })?;
            for row in rows {
                let (mint, amount) = row?;
                self.balances.insert(
                    mint,
                    BigDecimal::from_str(&amount).map_err(|_| {
                        rusqlite::Error::FromSqlConversionFailure(
                            1,
                            rusqlite::types::Type::Text,
                            Box::new(std::io::Error::new(
                                std::io::ErrorKind::InvalidData,
                                "Invalid decimal value in paper balance.",
                            )),
                        )
                    })?,
                );
            }
        }
        // Preserve terminal-order reservation rows as historical evidence. The active
        // reservation loader and transactional balance checks include only CREATED orders.
        transaction.commit()?;

        self.load_orders_and_fills()?;
        self.load_reservations()?;
        self.initial_balance = self.read_meta("initial_balance")?;
        if self.initial_balance.is_some() {
            self.initial_balance_mint = Some("USD".to_string());
        }
        Ok(())
    }

    fn load_orders_and_fills(&mut self) -> Result<(), PaperSimulatorError> {
        let connection = self.connect()?;
        self.orders.clear();
        self.processed_signals.clear();
        self.fills.clear();

        {
            let mut statement = connection.prepare(
                "SELECT order_id,signal_id,side,asset_mint,quantity,quote_mint,status,reason,created_at,details_json
                 FROM simulated_orders ORDER BY rowid",
            )?;
            let rows = statement.query_map([], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, String>(6)?,
                    row.get::<_, Option<String>>(7)?,
                    row.get::<_, String>(8)?,
                    row.get::<_, String>(9)?,
                ))
            })?;
            for row in rows {
                let (
                    order_id,
                    signal_id,
                    side,
                    asset_mint,
                    quantity,
                    quote_mint,
                    status,
                    reason,
                    created_at,
                    details_json,
                ) = row?;
                let details = serde_json::from_str(&details_json)?;
                self.processed_signals.insert(signal_id.clone());
                self.orders.insert(
                    order_id.clone(),
                    PaperOrder {
                        order_id,
                        signal_id,
                        side,
                        asset_mint,
                        quantity,
                        quote_mint,
                        status,
                        reason,
                        created_at,
                        details,
                    },
                );
            }
        }

        {
            let mut statement = connection.prepare(
                "SELECT f.fill_id,f.order_id,o.side,f.asset_mint,f.quantity,o.quote_mint,
                        f.reference_price,f.execution_price,f.gross_quote,f.fee,f.network_cost,
                        f.net_quote,f.currency,f.price_source,f.price_timestamp,
                        f.price_age_seconds,f.slippage_bps,f.created_at,
                        f.base_network_fee,f.priority_fee
                 FROM simulated_fills f JOIN simulated_orders o ON o.order_id=f.order_id
                 ORDER BY f.rowid",
            )?;
            let rows = statement.query_map([], |row| {
                Ok(PaperFill {
                    fill_id: row.get(0)?,
                    order_id: row.get(1)?,
                    side: row.get(2)?,
                    asset_mint: row.get(3)?,
                    quantity: row.get(4)?,
                    quote_mint: row.get(5)?,
                    reference_price: row.get(6)?,
                    execution_price: row.get(7)?,
                    gross_quote: row.get(8)?,
                    fee: row.get(9)?,
                    network_cost: row.get(10)?,
                    net_quote: row.get(11)?,
                    currency: row.get(12)?,
                    price_source: row.get(13)?,
                    price_timestamp: row.get(14)?,
                    price_age_seconds: row.get::<_, i64>(15)?.max(0) as u64,
                    slippage_bps: row.get::<_, i64>(16)?.clamp(0, u16::MAX as i64) as u16,
                    created_at: row.get(17)?,
                    base_network_fee: row.get(18)?,
                    priority_fee: row.get(19)?,
                })
            })?;
            for row in rows {
                self.fills.push(row?);
            }
        }

        Ok(())
    }

    fn load_reservations(&mut self) -> Result<(), PaperSimulatorError> {
        self.reservations.clear();
        if self.db_path.is_none() {
            return Ok(());
        }
        let connection = self.connect()?;
        let mut statement = connection.prepare(
            "SELECT r.order_id,r.mint,r.amount
             FROM simulator_reservations r
             JOIN simulated_orders o ON o.order_id=r.order_id
             WHERE o.status='CREATED'
             ORDER BY o.rowid",
        )?;
        let rows = statement.query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
            ))
        })?;
        for row in rows {
            let (order_id, mint, raw_amount) = row?;
            let amount = decimal_value(&raw_amount, "Persisted reservation amount", false)?;
            self.reservations
                .insert(order_id, BalanceReservation { mint, amount });
        }
        Ok(())
    }

    fn read_meta(&self, key: &str) -> Result<Option<String>, PaperSimulatorError> {
        if self.db_path.is_none() {
            return Ok(None);
        }
        let connection = self.connect()?;
        Ok(connection
            .query_row(
                "SELECT value FROM simulator_meta WHERE key=?1",
                [key],
                |row| row.get(0),
            )
            .optional()?)
    }

    fn persist(
        &self,
        order: &PaperOrder,
        balances: Option<&BTreeMap<String, BigDecimal>>,
        fill: Option<&PaperFill>,
    ) -> Result<(), PaperSimulatorError> {
        self.persist_with_reservation_release(order, balances, fill, false)
    }

    fn persist_with_reservation_release(
        &self,
        order: &PaperOrder,
        balances: Option<&BTreeMap<String, BigDecimal>>,
        fill: Option<&PaperFill>,
        release_reservation: bool,
    ) -> Result<(), PaperSimulatorError> {
        self.persist_with_reservation_release_and_commit_lease(
            order,
            balances,
            fill,
            release_reservation,
            None,
        )
    }

    fn persist_releasing_reservation(
        &self,
        order: &PaperOrder,
        balances: Option<&BTreeMap<String, BigDecimal>>,
        fill: Option<&PaperFill>,
    ) -> Result<(), PaperSimulatorError> {
        self.persist_with_reservation_release(order, balances, fill, true)
    }

    fn persist_with_reservation_release_and_commit_lease(
        &self,
        order: &PaperOrder,
        balances: Option<&BTreeMap<String, BigDecimal>>,
        fill: Option<&PaperFill>,
        release_reservation: bool,
        commit_lease: Option<&PaperCommitLease>,
    ) -> Result<(), PaperSimulatorError> {
        if self.db_path.is_none() {
            if commit_lease.is_some() {
                return Err(PaperSimulatorError::CommitLeaseDatabaseMismatch);
            }
            return Ok(());
        }
        let mut connection = self.connect()?;
        let transaction = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        if fill.is_some() {
            self.validate_commit_lease_in_transaction(&transaction, order, commit_lease)?;
        }
        Self::persist_order(&transaction, order)?;
        if release_reservation {
            transaction.execute(
                "DELETE FROM simulator_reservations WHERE order_id=?1",
                [&order.order_id],
            )?;
        }
        if let Some(balances) = balances {
            for (mint, amount) in balances {
                let stored_raw: Option<String> = transaction
                    .query_row(
                        "SELECT amount FROM simulator_balances WHERE mint=?1",
                        [mint],
                        |row| row.get(0),
                    )
                    .optional()?;
                let stored = stored_raw
                    .as_deref()
                    .map(|raw| decimal_value(raw, "Persisted virtual balance", true))
                    .transpose()?
                    .unwrap_or_else(BigDecimal::zero);
                let expected = self
                    .balances
                    .get(mint)
                    .cloned()
                    .unwrap_or_else(BigDecimal::zero);
                if stored != expected {
                    return Err(PaperSimulatorError::ConcurrentStateConflict);
                }
                let reserved = Self::persisted_reserved_balance(&transaction, mint, None)?;
                if amount < &reserved {
                    return Err(PaperSimulatorError::ConcurrentStateConflict);
                }
            }
            for (mint, amount) in balances {
                transaction.execute(
                    "INSERT INTO simulator_balances(mint,amount) VALUES(?1,?2)
                     ON CONFLICT(mint) DO UPDATE SET amount=excluded.amount",
                    params![mint, amount.to_string()],
                )?;
            }
        }
        if let Some(fill) = fill {
            transaction.execute(
                "INSERT INTO simulated_fills(
                    fill_id,order_id,asset_mint,quantity,reference_price,execution_price,
                    gross_quote,fee,network_cost,net_quote,currency,price_source,price_timestamp,
                    price_age_seconds,slippage_bps,created_at,base_network_fee,priority_fee
                 ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18)",
                params![
                    fill.fill_id,
                    fill.order_id,
                    fill.asset_mint,
                    fill.quantity,
                    fill.reference_price,
                    fill.execution_price,
                    fill.gross_quote,
                    fill.fee,
                    fill.network_cost,
                    fill.net_quote,
                    fill.currency,
                    fill.price_source,
                    fill.price_timestamp,
                    fill.price_age_seconds as i64,
                    i64::from(fill.slippage_bps),
                    fill.created_at,
                    fill.base_network_fee,
                    fill.priority_fee
                ],
            )?;
        }
        transaction.commit()?;
        Ok(())
    }

    fn persist_new_order_with_commit_lease(
        &self,
        order: &PaperOrder,
        reservation: Option<&BalanceReservation>,
        commit_lease: Option<&PaperCommitLease>,
    ) -> Result<bool, PaperSimulatorError> {
        if self.db_path.is_none() {
            if commit_lease.is_some() {
                return Err(PaperSimulatorError::CommitLeaseDatabaseMismatch);
            }
            if let Some(reservation) = reservation {
                if reservation.amount > self.available_balance(&reservation.mint) {
                    return Ok(false);
                }
            }
            self.persist(order, None, None)?;
            return Ok(true);
        }

        let mut connection = self.connect()?;
        let transaction = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        self.validate_commit_lease_in_transaction(&transaction, order, commit_lease)?;
        if let Some(reservation) = reservation {
            let stored_raw: Option<String> = transaction
                .query_row(
                    "SELECT amount FROM simulator_balances WHERE mint=?1",
                    [&reservation.mint],
                    |row| row.get(0),
                )
                .optional()?;
            let stored = stored_raw
                .as_deref()
                .map(|raw| decimal_value(raw, "Persisted virtual balance", true))
                .transpose()?
                .unwrap_or_else(BigDecimal::zero);
            let reserved = Self::persisted_reserved_balance(&transaction, &reservation.mint, None)?;
            if reservation.amount > stored - reserved {
                return Ok(false);
            }
        }

        Self::persist_order(&transaction, order)?;
        if let Some(reservation) = reservation {
            transaction.execute(
                "INSERT INTO simulator_reservations(order_id,mint,amount) VALUES(?1,?2,?3)",
                params![
                    order.order_id,
                    reservation.mint,
                    reservation.amount.normalized().to_plain_string()
                ],
            )?;
        }
        transaction.commit()?;
        Ok(true)
    }

    fn persisted_reserved_balance(
        transaction: &Transaction<'_>,
        mint: &str,
        exclude_order_id: Option<&str>,
    ) -> Result<BigDecimal, PaperSimulatorError> {
        let mut statement = transaction.prepare(
            "SELECT r.amount
             FROM simulator_reservations r
             JOIN simulated_orders o ON o.order_id=r.order_id
             WHERE r.mint=?1 AND o.status='CREATED'
               AND (?2 IS NULL OR r.order_id<>?2)",
        )?;
        let rows = statement.query_map(params![mint, exclude_order_id], |row| {
            row.get::<_, String>(0)
        })?;
        let mut total = BigDecimal::zero();
        for row in rows {
            total += decimal_value(&row?, "Persisted reservation amount", false)?;
        }
        Ok(total)
    }

    fn persist_order(
        transaction: &Transaction<'_>,
        order: &PaperOrder,
    ) -> Result<(), PaperSimulatorError> {
        let details = serde_json::to_string(&order.details)?;
        transaction.execute(
            "INSERT INTO simulated_orders(
                order_id,signal_id,side,asset_mint,quantity,quote_mint,status,reason,created_at,details_json
             ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)
             ON CONFLICT(order_id) DO UPDATE SET
                quantity=excluded.quantity,status=excluded.status,reason=excluded.reason,
                details_json=excluded.details_json",
            params![
                order.order_id, order.signal_id, order.side, order.asset_mint, order.quantity,
                order.quote_mint, order.status, order.reason, order.created_at, details
            ],
        )?;
        Ok(())
    }

    pub fn balances(&self) -> &BTreeMap<String, BigDecimal> {
        &self.balances
    }

    pub fn reserved_balance(&self, mint: &str) -> BigDecimal {
        self.reservations
            .values()
            .filter(|reservation| reservation.mint == mint)
            .fold(BigDecimal::zero(), |total, reservation| {
                total + &reservation.amount
            })
    }

    pub fn available_balance(&self, mint: &str) -> BigDecimal {
        let balance = self
            .balances
            .get(mint)
            .cloned()
            .unwrap_or_else(BigDecimal::zero);
        let available = balance - self.reserved_balance(mint);
        if available < BigDecimal::zero() {
            BigDecimal::zero()
        } else {
            available
        }
    }

    fn available_balance_for_order(&self, mint: &str, order_id: &str) -> BigDecimal {
        let balance = self
            .balances
            .get(mint)
            .cloned()
            .unwrap_or_else(BigDecimal::zero);
        let reserved = self
            .reservations
            .iter()
            .filter(|(reserved_order_id, reservation)| {
                reservation.mint == mint && reserved_order_id.as_str() != order_id
            })
            .fold(BigDecimal::zero(), |total, (_, reservation)| {
                total + &reservation.amount
            });
        let available = balance - reserved;
        if available < BigDecimal::zero() {
            BigDecimal::zero()
        } else {
            available
        }
    }

    pub fn orders(&self) -> &BTreeMap<String, PaperOrder> {
        &self.orders
    }
    pub fn fills(&self) -> &[PaperFill] {
        &self.fills
    }

    pub fn create_order(
        &mut self,
        request: CreateOrderRequest<'_>,
    ) -> Result<Value, PaperSimulatorError> {
        self.create_order_inner(request, None)
    }

    pub fn create_order_with_commit_lease(
        &mut self,
        request: CreateOrderRequest<'_>,
        commit_lease: &PaperCommitLease,
    ) -> Result<Value, PaperSimulatorError> {
        self.create_order_inner(request, Some(commit_lease))
    }

    fn create_order_inner(
        &mut self,
        request: CreateOrderRequest<'_>,
        commit_lease: Option<&PaperCommitLease>,
    ) -> Result<Value, PaperSimulatorError> {
        let CreateOrderRequest {
            signal_id,
            side,
            asset_mint,
            quantity,
            quote_mint,
            created_at,
            details,
        } = request;
        if signal_id.trim().is_empty() {
            return Err(PaperSimulatorError::InvalidInput(
                "Signal ID is required for deduplication.".to_string(),
            ));
        }
        if self.processed_signals.contains(signal_id) {
            return Ok(json!({"status":"DUPLICATE","signal_id":signal_id}));
        }
        if !matches!(side, "BUY" | "SELL") {
            return Err(PaperSimulatorError::InvalidInput(
                "Side must be BUY or SELL.".to_string(),
            ));
        }
        if asset_mint.trim().is_empty() || quote_mint.trim().is_empty() || asset_mint == quote_mint
        {
            return Err(PaperSimulatorError::InvalidInput(
                "Distinct asset and quote mints are required.".to_string(),
            ));
        }
        let qty = decimal_value(quantity, "Order quantity", false)?;
        crate::pnl::parse_timestamp(created_at)?;

        // Check the persistent unique key before mutating in-memory state. SQLite's
        // UNIQUE constraint remains the final idempotency boundary across processes.
        if self.db_path.is_some() {
            let connection = self.connect()?;
            let existing: Option<String> = connection
                .query_row(
                    "SELECT order_id FROM simulated_orders WHERE signal_id=?1",
                    [signal_id],
                    |row| row.get(0),
                )
                .optional()?;
            if existing.is_some() {
                self.processed_signals.insert(signal_id.to_string());
                return Ok(json!({"status":"DUPLICATE","signal_id":signal_id}));
            }
        }

        let mut order_details = Map::new();
        order_details.insert("mode".to_string(), json!("PAPER_SIMULATION"));
        order_details.insert("real_trading".to_string(), json!(false));
        order_details.insert("transaction_broadcast".to_string(), json!(false));
        if let Some(Value::Object(extra)) = details {
            for (key, value) in extra {
                order_details.insert(key, value);
            }
        }
        if order_details.get("origin").and_then(Value::as_str) == Some("AUTOMATIC_WALLET_COPY") {
            if let Some(lease) = commit_lease {
                order_details.insert("monitor_lease_scope".to_string(), json!(lease.scope()));
            }
        }

        // The order owns exactly one reservation. Automatic BUYs reserve their
        // all-in USD budget; SELLs reserve their token quantity. Older BUY orders
        // with only target_notional_usd retain a conservative notional reservation.
        let explicit_reservation = order_details
            .get("reservation_mint")
            .and_then(Value::as_str)
            .zip(
                order_details
                    .get("reservation_amount")
                    .and_then(Value::as_str),
            );
        let reservation = if let Some((mint, raw_amount)) = explicit_reservation {
            let amount = decimal_value(raw_amount, "Order reservation", false)?;
            if mint.trim().is_empty() {
                return Err(PaperSimulatorError::InvalidInput(
                    "Reservation mint is required.".to_string(),
                ));
            }
            Some(BalanceReservation {
                mint: mint.to_string(),
                amount,
            })
        } else if side == "SELL" {
            Some(BalanceReservation {
                mint: asset_mint.to_string(),
                amount: qty.clone(),
            })
        } else {
            let raw_budget = order_details
                .get("target_budget_usd")
                .and_then(Value::as_str)
                .or_else(|| {
                    order_details
                        .get("target_notional_usd")
                        .and_then(Value::as_str)
                });
            raw_budget
                .and_then(|raw| decimal_value(raw, "Order reservation", false).ok())
                .map(|amount| BalanceReservation {
                    mint: quote_mint.to_string(),
                    amount,
                })
        };
        if let Some(reservation) = &reservation {
            order_details.insert("reservation_mint".to_string(), json!(reservation.mint));
            order_details.insert(
                "reservation_amount".to_string(),
                json!(reservation.amount.normalized().to_plain_string()),
            );
            order_details.insert("reservation_state".to_string(), json!("RESERVED"));
        }

        let mut order = PaperOrder {
            order_id: Uuid::new_v4().to_string(),
            signal_id: signal_id.to_string(),
            side: side.to_string(),
            asset_mint: asset_mint.to_string(),
            quantity: qty.to_string(),
            quote_mint: quote_mint.to_string(),
            status: "CREATED".to_string(),
            reason: None,
            created_at: created_at.to_string(),
            details: Value::Object(order_details),
        };

        let reservation_created = match self.persist_new_order_with_commit_lease(
            &order,
            reservation.as_ref(),
            commit_lease,
        ) {
            Ok(created) => created,
            Err(error) => {
                if matches!(&error, PaperSimulatorError::Database(rusqlite::Error::SqliteFailure(code, _)) if code.code == rusqlite::ErrorCode::ConstraintViolation)
                {
                    return Ok(json!({"status":"DUPLICATE","signal_id":signal_id}));
                }
                return Err(error);
            }
        };
        if !reservation_created {
            if self.db_path.is_some() {
                // Another process may have reserved funds after this instance
                // loaded its snapshot. Refresh the reservation view before exposing it.
                self.load_reservations()?;
            }
            order.status = "REJECTED".to_string();
            order.reason = Some(
                "Insufficient available virtual balance; existing pending orders retain their reservations."
                    .to_string(),
            );
            set_detail(&mut order.details, "execution_state", json!("REJECTED"));
            set_detail(&mut order.details, "reservation_state", json!("REJECTED"));
            self.persist(&order, None, None)?;
        } else if let Some(reservation) = reservation {
            self.reservations
                .insert(order.order_id.clone(), reservation);
        }
        self.processed_signals.insert(signal_id.to_string());
        self.orders.insert(order.order_id.clone(), order.clone());
        Ok(serde_json::to_value(order)?)
    }

    pub fn set_initial_virtual_balance(
        &mut self,
        amount: &str,
        mint: &str,
    ) -> Result<Value, PaperSimulatorError> {
        if mint.trim().is_empty() || mint.trim().len() > 128 {
            return Err(PaperSimulatorError::InvalidInput(
                "A token mint or paper asset symbol (max 128 characters) is required.".to_string(),
            ));
        }
        let value = decimal_value(amount, "Initial virtual balance", true)?;

        if self.db_path.is_some() {
            // Re-check the persisted state only after acquiring the IMMEDIATE write
            // transaction. A second process may have opened this database while blank.
            let mut connection = self.connect()?;
            let transaction =
                connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
            let stored: Option<String> = transaction
                .query_row(
                    "SELECT value FROM simulator_meta WHERE key='initial_balance'",
                    [],
                    |row| row.get(0),
                )
                .optional()?;
            let persisted_balance: Option<String> = transaction
                .query_row(
                    "SELECT amount FROM simulator_balances WHERE mint=?1",
                    [mint],
                    |row| row.get(0),
                )
                .optional()?;

            if let Some(existing) = stored {
                let old = decimal_value(&existing, "Stored initial balance", true)?;
                let balance = persisted_balance.ok_or_else(|| {
                    PaperSimulatorError::InvalidInput(
                        "Stored starting balance metadata has no matching asset balance."
                            .to_string(),
                    )
                })?;
                let current = decimal_value(&balance, "Stored asset balance", true)?;
                if old != value || current != value || mint != "USD" {
                    return Err(PaperSimulatorError::InvalidInput(
                        "Starting balance has already been set and cannot be changed.".to_string(),
                    ));
                }
                transaction.commit()?;
                self.balances.insert(mint.to_string(), current);
                self.initial_balance = Some(existing);
                self.initial_balance_mint = Some(mint.to_string());
                return Ok(
                    json!({"mint":mint,"initial_balance":value.to_string(),"balance":value.to_string(),"simulated":true,"real_trading":false,"transaction_broadcast":false}),
                );
            }

            if persisted_balance.is_some() {
                return Err(PaperSimulatorError::InvalidInput(
                    "An existing paper balance has no initial-balance record; refusing to overwrite it."
                        .to_string(),
                ));
            }

            let has_filled_order: bool = transaction.query_row(
                "SELECT EXISTS(SELECT 1 FROM simulated_orders WHERE status='FILLED')",
                [],
                |row| row.get(0),
            )?;
            let has_active_reservation: bool = transaction.query_row(
                "SELECT EXISTS(
                    SELECT 1
                    FROM simulator_reservations r
                    JOIN simulated_orders o ON o.order_id=r.order_id
                    WHERE o.status='CREATED'
                )",
                [],
                |row| row.get(0),
            )?;
            if has_filled_order || has_active_reservation {
                return Err(PaperSimulatorError::InvalidInput(
                    "Starting balance cannot be changed after a paper order has filled or reserved funds."
                        .to_string(),
                ));
            }

            let persisted_reserved = Self::persisted_reserved_balance(&transaction, mint, None)?;
            if value < persisted_reserved {
                return Err(PaperSimulatorError::InvalidInput(
                    "Starting balance cannot be set below funds reserved by pending orders."
                        .to_string(),
                ));
            }
            // Plain INSERTs intentionally fail on a concurrent or pre-existing row;
            // the transaction above has already serialized the blank-ledger check.
            transaction.execute(
                "INSERT INTO simulator_balances(mint,amount) VALUES(?1,?2)",
                params![mint, value.to_string()],
            )?;
            transaction.execute(
                "INSERT INTO simulator_meta(key,value) VALUES('initial_balance',?1)",
                [value.to_string()],
            )?;
            transaction.commit()?;
        } else {
            if let Some(existing) = self.initial_balance.as_deref() {
                let old = decimal_value(existing, "Stored initial balance", true)?;
                if old != value || self.initial_balance_mint.as_deref().unwrap_or("USD") != mint {
                    return Err(PaperSimulatorError::InvalidInput(
                        "Starting balance has already been set and cannot be changed.".to_string(),
                    ));
                }
                if self.balances.get(mint) != Some(&value) {
                    return Err(PaperSimulatorError::InvalidInput(
                        "The stored starting balance does not match this asset balance."
                            .to_string(),
                    ));
                }
                return Ok(
                    json!({"mint":mint,"initial_balance":value.to_string(),"balance":value.to_string(),"simulated":true,"real_trading":false,"transaction_broadcast":false}),
                );
            }
            if self.orders.values().any(|order| order.status == "FILLED")
                || !self.reservations.is_empty()
            {
                return Err(PaperSimulatorError::InvalidInput(
                    "Starting balance cannot be changed after a paper order has filled or reserved funds."
                        .to_string(),
                ));
            }
        }

        self.balances.insert(mint.to_string(), value.clone());
        self.initial_balance = Some(value.to_string());
        self.initial_balance_mint = Some(mint.to_string());
        Ok(
            json!({"mint":mint,"initial_balance":value.to_string(),"balance":value.to_string(),"simulated":true,"real_trading":false,"transaction_broadcast":false}),
        )
    }

    pub fn set_virtual_balance(
        &mut self,
        amount: &str,
        mint: &str,
    ) -> Result<Value, PaperSimulatorError> {
        if mint.trim().is_empty() || mint.trim().len() > 128 {
            return Err(PaperSimulatorError::InvalidInput(
                "A virtual balance currency is required.".to_string(),
            ));
        }
        let value = decimal_value(amount, "Virtual balance", true)?;
        if value < self.reserved_balance(mint) {
            return Err(PaperSimulatorError::InvalidInput(
                "Virtual balance cannot be reduced below funds reserved by pending orders."
                    .to_string(),
            ));
        }
        self.persist_balance(mint, &value, true)?;
        self.balances.insert(mint.to_string(), value.clone());
        Ok(
            json!({"mint":mint,"balance":value.to_string(),"simulated":true,"real_trading":false,"transaction_broadcast":false}),
        )
    }

    pub fn add_virtual_balance(
        &mut self,
        mint: &str,
        amount: &str,
    ) -> Result<Value, PaperSimulatorError> {
        if mint.trim().is_empty() || mint.trim().len() > 128 {
            return Err(PaperSimulatorError::InvalidInput(
                "A token mint or paper asset symbol (max 128 characters) is required.".to_string(),
            ));
        }
        let value = decimal_value(amount, "Virtual funding amount", false)?;
        let updated = self
            .balances
            .get(mint)
            .cloned()
            .unwrap_or_else(BigDecimal::zero)
            + &value;
        self.persist_balance(mint, &updated, false)?;
        self.balances.insert(mint.to_string(), updated.clone());
        Ok(
            json!({"mint":mint,"added":value.to_string(),"balance":updated.to_string(),"simulated":true,"real_trading":false,"transaction_broadcast":false}),
        )
    }

    fn persist_balance(
        &self,
        mint: &str,
        value: &BigDecimal,
        set_initial_if_missing: bool,
    ) -> Result<(), PaperSimulatorError> {
        if self.db_path.is_none() {
            return Ok(());
        }
        let mut connection = self.connect()?;
        let transaction = connection.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let persisted_reserved = Self::persisted_reserved_balance(&transaction, mint, None)?;
        if value < &persisted_reserved {
            return Err(PaperSimulatorError::InvalidInput(
                "Virtual balance cannot be reduced below funds reserved by pending orders."
                    .to_string(),
            ));
        }
        transaction.execute(
            "INSERT INTO simulator_balances(mint,amount) VALUES(?1,?2)
             ON CONFLICT(mint) DO UPDATE SET amount=excluded.amount",
            params![mint, value.to_string()],
        )?;
        if set_initial_if_missing {
            transaction.execute(
                "INSERT INTO simulator_meta(key,value) VALUES('initial_balance',?1)
                 ON CONFLICT(key) DO NOTHING",
                [value.to_string()],
            )?;
        }
        transaction.commit()?;
        Ok(())
    }

    pub fn cancel_order(&mut self, order_id: &str) -> Result<Value, PaperSimulatorError> {
        self.cancel_order_with_reason(order_id, "Cancelled before simulated execution.")
    }

    pub fn cancel_order_with_reason(
        &mut self,
        order_id: &str,
        reason: &str,
    ) -> Result<Value, PaperSimulatorError> {
        let safe_reason = reason.trim();
        if safe_reason.is_empty() || safe_reason.len() > 300 {
            return Err(PaperSimulatorError::InvalidInput(
                "Cancellation reason must contain 1 to 300 characters.".to_string(),
            ));
        }
        let mut order = self
            .orders
            .get(order_id)
            .cloned()
            .ok_or(PaperSimulatorError::OrderNotFound)?;
        if order.status != "CREATED" {
            return Ok(
                json!({"status":"REJECTED","reason":"Only unexecuted orders can be cancelled."}),
            );
        }
        order.status = "CANCELLED".to_string();
        order.reason = Some(safe_reason.to_string());
        if let Some(details) = order.details.as_object_mut() {
            details.insert(
                "execution_state".to_string(),
                Value::String("CANCELLED".to_string()),
            );
            if self.reservations.contains_key(order_id) {
                details.insert("reservation_state".to_string(), json!("RELEASED"));
            }
            details.insert(
                "paper_copy_skip_reason".to_string(),
                Value::String(safe_reason.to_string()),
            );
        }
        self.persist_releasing_reservation(&order, None, None)?;
        self.reservations.remove(order_id);
        self.orders.insert(order_id.to_string(), order.clone());
        Ok(serde_json::to_value(order)?)
    }

    /// Update an unexecuted paper order quantity and persist it atomically.
    pub fn set_order_quantity(
        &mut self,
        order_id: &str,
        quantity: &str,
    ) -> Result<bool, PaperSimulatorError> {
        let mut order = self
            .orders
            .get(order_id)
            .cloned()
            .ok_or(PaperSimulatorError::OrderNotFound)?;
        if order.status != "CREATED" {
            return Ok(false);
        }
        let parsed = decimal_value(quantity, "Order quantity", false)?;
        if let Some(reservation) = self.reservations.get(order_id) {
            if reservation.mint == order.asset_mint && reservation.amount != parsed {
                return Err(PaperSimulatorError::InvalidInput(
                    "A reserved SELL quantity cannot be changed; cancel and recreate the order."
                        .to_string(),
                ));
            }
        }
        order.quantity = parsed.to_string();
        self.persist(&order, None, None)?;
        self.orders.insert(order_id.to_string(), order);
        Ok(true)
    }

    pub fn execute_order(
        &mut self,
        order_id: &str,
        market_price: Option<&MarketPrice>,
        now: &str,
        policy: &ExecutionPolicy,
        rpc_ok: bool,
    ) -> Result<Value, PaperSimulatorError> {
        self.execute_order_inner(order_id, market_price, now, policy, rpc_ok, None)
    }

    pub fn execute_order_with_commit_lease(
        &mut self,
        order_id: &str,
        market_price: Option<&MarketPrice>,
        now: &str,
        policy: &ExecutionPolicy,
        rpc_ok: bool,
        commit_lease: &PaperCommitLease,
    ) -> Result<Value, PaperSimulatorError> {
        self.execute_order_inner(
            order_id,
            market_price,
            now,
            policy,
            rpc_ok,
            Some(commit_lease),
        )
    }

    fn execute_order_inner(
        &mut self,
        order_id: &str,
        market_price: Option<&MarketPrice>,
        now: &str,
        policy: &ExecutionPolicy,
        rpc_ok: bool,
        commit_lease: Option<&PaperCommitLease>,
    ) -> Result<Value, PaperSimulatorError> {
        let mut order = self
            .orders
            .get(order_id)
            .cloned()
            .ok_or(PaperSimulatorError::OrderNotFound)?;
        if order.status != "CREATED" {
            return Ok(json!({"status":"REJECTED","reason":"Order is not awaiting execution."}));
        }
        if !rpc_ok {
            return self.wait_for_market_data(
                &mut order,
                "RPC/provider data unavailable; retrying without a fill.",
            );
        }

        let Some(price) = market_price else {
            return self.wait_for_market_data(&mut order, "Market price unavailable; retrying.");
        };
        if price.validate().is_err() {
            return self.reject_order(&mut order, "Market price is invalid.");
        }
        let price_is_fresh = match price.is_fresh(policy.max_price_age_seconds, Some(now)) {
            Ok(is_fresh) => is_fresh,
            Err(_) => return self.reject_order(&mut order, "Market price timestamp is invalid."),
        };
        if price.mint != order.asset_mint || !price_is_fresh {
            return self.wait_for_market_data(
                &mut order,
                "Market price is stale or for a different token; retrying without a fill.",
            );
        }

        if let Some(liquidity) = &price.liquidity_usd {
            let liquidity_age = price.liquidity_age_seconds(Some(now))?.unwrap_or(u64::MAX);
            let minimum = decimal_value(&policy.min_liquidity_usd, "Minimum USD liquidity", true)?;
            if liquidity_age > policy.max_liquidity_age_seconds || liquidity < &minimum {
                return self.wait_for_market_data(&mut order, "Liquidity is stale or below the configured USD minimum; retrying without a fill.");
            }
        } else if policy.require_liquidity {
            return self.wait_for_market_data(
                &mut order,
                "Liquidity data unavailable; retrying without a fill.",
            );
        }

        if policy.slippage_bps > 10_000 || policy.fee_bps > 10_000 {
            return self.reject_order(
                &mut order,
                "Slippage and trading-fee basis points must be between 0 and 10000.",
            );
        }
        let minimum_order_value_raw = match order.details.get("minimum_order_value_usd").cloned() {
            None | Some(Value::Null) => policy.min_order_value_usd.clone(),
            Some(Value::String(value)) => value,
            Some(_) => {
                return self.reject_order(&mut order, "Minimum order value is invalid.");
            }
        };
        let minimum_order_value =
            match decimal_value(&minimum_order_value_raw, "Minimum order value USD", false) {
                Ok(value) => value,
                Err(_) => return self.reject_order(&mut order, "Minimum order value is invalid."),
            };
        let minimum_order_quantity_raw = match order.details.get("minimum_order_quantity").cloned()
        {
            None | Some(Value::Null) => policy.min_order_quantity.clone(),
            Some(Value::String(value)) => value,
            Some(_) => {
                return self.reject_order(&mut order, "Minimum order quantity is invalid.");
            }
        };
        let minimum_order_quantity =
            match decimal_value(&minimum_order_quantity_raw, "Minimum order quantity", false) {
                Ok(value) => value,
                Err(_) => {
                    return self.reject_order(&mut order, "Minimum order quantity is invalid.")
                }
            };
        let quantity_step_raw = match order.details.get("asset_quantity_step").cloned() {
            None | Some(Value::Null) => policy.min_order_quantity.clone(),
            Some(Value::String(value)) => value,
            Some(_) => {
                return self.reject_order(&mut order, "Token quantity step is invalid.");
            }
        };
        let quantity_step = match decimal_value(&quantity_step_raw, "Token quantity step", false) {
            Ok(value) => value,
            Err(_) => return self.reject_order(&mut order, "Token quantity step is invalid."),
        };
        let reference_price = price.price.clone();
        let slip_factor = BigDecimal::from(10_000_i64 + i64::from(policy.slippage_bps))
            / BigDecimal::from(10_000_i64);
        let execution_price = if order.side == "BUY" {
            &reference_price * slip_factor
        } else {
            &reference_price
                * (BigDecimal::from(10_000_i64 - i64::from(policy.slippage_bps))
                    / BigDecimal::from(10_000_i64))
        };
        let fee_rate = BigDecimal::from(i64::from(policy.fee_bps)) / BigDecimal::from(10_000_i64);
        let fee_multiplier = BigDecimal::from(1) + &fee_rate;
        let base_network_fee =
            match decimal_value(&policy.network_cost, "Base network fee USD", true) {
                Ok(value) => value,
                Err(_) => {
                    return self.reject_order(&mut order, "Configured base network fee is invalid.")
                }
            };
        let priority_fee = match decimal_value(&policy.priority_fee_usd, "Priority fee USD", true) {
            Ok(value) => value,
            Err(_) => return self.reject_order(&mut order, "Configured priority fee is invalid."),
        };
        let network = &base_network_fee + &priority_fee;
        if network > 1_000 {
            return self.reject_order(
                &mut order,
                "Combined simulated network and priority fees exceed the $1,000 per-fill safety limit.",
            );
        }

        let target_budget = match order.details.get("target_budget_usd").cloned() {
            None | Some(Value::Null) => None,
            Some(Value::String(value)) => {
                match decimal_value(&value, "Target all-in USD BUY budget", false) {
                    Ok(value) => Some(value),
                    Err(_) => {
                        return self
                            .reject_order(&mut order, "Target all-in USD BUY budget is invalid.");
                    }
                }
            }
            Some(_) => {
                return self.reject_order(&mut order, "Target all-in USD BUY budget is invalid.");
            }
        };
        let mut quantity = match decimal_value(&order.quantity, "Order quantity", false) {
            Ok(value) => value,
            Err(_) => return self.reject_order(&mut order, "Order quantity is invalid."),
        };
        if let Some(budget) = target_budget {
            if order.side != "BUY" {
                return self.reject_order(
                    &mut order,
                    "An all-in USD BUY budget can only be used by a BUY order.",
                );
            }
            let quote_balance = self.available_balance_for_order(&order.quote_mint, order_id);
            if budget > quote_balance {
                return self.reject_order(
                    &mut order,
                    "Insufficient simulated quote balance for the configured BUY budget.",
                );
            }
            if budget <= network {
                return self.reject_order(
                    &mut order,
                    "The configured BUY budget does not cover simulated network cost.",
                );
            }
            let all_in_cost_per_token = &execution_price * &fee_multiplier;
            if all_in_cost_per_token <= BigDecimal::zero() {
                return self.reject_order(
                    &mut order,
                    "The simulated BUY execution price and fees are invalid.",
                );
            }
            quantity = (&budget - &network) / all_in_cost_per_token;
            if quantity <= BigDecimal::zero() {
                return self.reject_order(
                    &mut order,
                    "The configured BUY budget produces no positive token quantity.",
                );
            }
        } else if order
            .details
            .get("target_notional_usd")
            .is_some_and(|value| !value.is_null())
        {
            // Backward compatibility for pending orders persisted before the
            // all-in budget contract was introduced.
            let Some(target) = order
                .details
                .get("target_notional_usd")
                .and_then(Value::as_str)
            else {
                return self.reject_order(&mut order, "Target USD paper order size is invalid.");
            };
            let target_value = match decimal_value(target, "Target USD paper order size", false) {
                Ok(value) => value,
                Err(_) => {
                    return self.reject_order(&mut order, "Target USD paper order size is invalid.")
                }
            };
            quantity = target_value / &price.price;
        }

        // Token balances are integer atomic units. Round down to a whole
        // quantity step so paper fills never invent fractional base units or
        // exceed an all-in BUY budget because of decimal division precision.
        let whole_steps = (&quantity / &quantity_step).with_scale_round(0, RoundingMode::Down);
        quantity = whole_steps * &quantity_step;
        order.quantity = quantity.normalized().to_plain_string();

        if quantity < minimum_order_quantity {
            return self.reject_order(
                &mut order,
                "Order quantity is below the configured minimum token quantity.",
            );
        }

        let gross = &quantity * &execution_price;
        if gross < minimum_order_value {
            return self.reject_order(
                &mut order,
                "Order value is below the configured minimum USD order value.",
            );
        }
        let fee = &gross * &fee_rate;
        let total_cost_or_proceeds = if order.side == "BUY" {
            &gross + &fee + &network
        } else {
            &gross - &fee - &network
        };
        if total_cost_or_proceeds < BigDecimal::zero() {
            return self.reject_order(&mut order, "Costs exceed simulated sale proceeds.");
        }

        let mut balances = self.balances.clone();
        let asset_balance = balances
            .get(&order.asset_mint)
            .cloned()
            .unwrap_or_else(BigDecimal::zero);
        let quote_balance = balances
            .get(&order.quote_mint)
            .cloned()
            .unwrap_or_else(BigDecimal::zero);
        if order.side == "BUY" {
            let spendable_quote = self.available_balance_for_order(&order.quote_mint, order_id);
            if spendable_quote < total_cost_or_proceeds {
                return self.reject_order(&mut order, "Insufficient simulated quote balance.");
            }
            balances.insert(
                order.quote_mint.clone(),
                quote_balance - &total_cost_or_proceeds,
            );
            balances.insert(order.asset_mint.clone(), asset_balance + &quantity);
        } else {
            let spendable_asset = self.available_balance_for_order(&order.asset_mint, order_id);
            if spendable_asset < quantity {
                return self.reject_order(
                    &mut order,
                    "Insufficient simulated asset balance after pending-order reservations.",
                );
            }
            balances.insert(order.asset_mint.clone(), asset_balance - &quantity);
            balances.insert(
                order.quote_mint.clone(),
                quote_balance + &total_cost_or_proceeds,
            );
        }

        let fill = PaperFill {
            fill_id: Uuid::new_v4().to_string(),
            order_id: order.order_id.clone(),
            side: order.side.clone(),
            asset_mint: order.asset_mint.clone(),
            quantity: quantity.normalized().to_plain_string(),
            quote_mint: order.quote_mint.clone(),
            reference_price: reference_price.to_string(),
            execution_price: execution_price.to_string(),
            gross_quote: gross.to_string(),
            fee: fee.to_string(),
            base_network_fee: base_network_fee.normalized().to_plain_string(),
            priority_fee: priority_fee.normalized().to_plain_string(),
            network_cost: network.normalized().to_plain_string(),
            net_quote: total_cost_or_proceeds.to_string(),
            currency: "USD".to_string(),
            price_source: price.source.clone(),
            price_timestamp: price.observed_at.clone(),
            price_age_seconds: price.age_seconds(Some(now))?,
            slippage_bps: policy.slippage_bps,
            created_at: now.to_string(),
        };

        order.status = "FILLED".to_string();
        order.reason = None;
        if order
            .details
            .get("target_budget_usd")
            .is_some_and(|value| !value.is_null())
        {
            set_detail(
                &mut order.details,
                "buy_budget_used_usd",
                json!(total_cost_or_proceeds.normalized().to_plain_string()),
            );
        }
        set_detail(
            &mut order.details,
            "minimum_order_value_usd",
            json!(minimum_order_value.normalized().to_plain_string()),
        );
        set_detail(
            &mut order.details,
            "minimum_order_quantity",
            json!(minimum_order_quantity.normalized().to_plain_string()),
        );
        set_detail(
            &mut order.details,
            "asset_quantity_step",
            json!(quantity_step.normalized().to_plain_string()),
        );
        set_detail(
            &mut order.details,
            "order_value_usd",
            json!(gross.normalized().to_plain_string()),
        );
        set_detail(&mut order.details, "execution_state", json!("FILLED"));
        set_detail(
            &mut order.details,
            "reference_price",
            json!(reference_price.to_string()),
        );
        set_detail(
            &mut order.details,
            "execution_price",
            json!(execution_price.to_string()),
        );
        set_detail(&mut order.details, "fee", json!(fee.to_string()));
        set_detail(&mut order.details, "trading_fee_bps", json!(policy.fee_bps));
        set_detail(
            &mut order.details,
            "base_network_fee_usd",
            json!(base_network_fee.normalized().to_plain_string()),
        );
        set_detail(
            &mut order.details,
            "priority_fee_usd",
            json!(priority_fee.normalized().to_plain_string()),
        );
        set_detail(
            &mut order.details,
            "network_cost",
            json!(network.normalized().to_plain_string()),
        );
        set_detail(&mut order.details, "fill_id", json!(fill.fill_id));
        if self.reservations.contains_key(order_id) {
            set_detail(&mut order.details, "reservation_state", json!("CONSUMED"));
        }

        // This single SQLite transaction commits the order, balance changes,
        // fill, and reservation release together.
        self.persist_with_reservation_release_and_commit_lease(
            &order,
            Some(&balances),
            Some(&fill),
            true,
            commit_lease,
        )?;
        self.reservations.remove(order_id);
        self.orders.insert(order_id.to_string(), order.clone());
        self.balances = balances;
        self.fills.push(fill.clone());

        Ok(json!({
            "status":"FILLED","simulated":true,"real_trading":false,
            "transaction_broadcast":false,
            "order":order,
            "fill":fill
        }))
    }

    fn wait_for_market_data(
        &mut self,
        order: &mut PaperOrder,
        reason: &str,
    ) -> Result<Value, PaperSimulatorError> {
        order.status = "CREATED".to_string();
        order.reason = Some(reason.to_string());
        set_detail(
            &mut order.details,
            "execution_state",
            json!("WAITING_FOR_MARKET_DATA"),
        );
        self.persist(order, None, None)?;
        self.orders.insert(order.order_id.clone(), order.clone());
        Ok(json!({
            "status":"WAITING_FOR_MARKET_DATA","reason":reason,
            "simulated":true,"real_trading":false,"transaction_broadcast":false
        }))
    }

    fn reject_order(
        &mut self,
        order: &mut PaperOrder,
        reason: &str,
    ) -> Result<Value, PaperSimulatorError> {
        order.status = "REJECTED".to_string();
        order.reason = Some(reason.to_string());
        set_detail(&mut order.details, "execution_state", json!("REJECTED"));
        if self.reservations.contains_key(&order.order_id) {
            set_detail(&mut order.details, "reservation_state", json!("RELEASED"));
        }
        self.persist_releasing_reservation(order, None, None)?;
        self.reservations.remove(&order.order_id);
        self.orders.insert(order.order_id.clone(), order.clone());
        Ok(json!({
            "status":"REJECTED","reason":reason,
            "simulated":true,"real_trading":false,"transaction_broadcast":false
        }))
    }

    fn rebuild_pnl_ledger(
        &self,
    ) -> Result<(AverageCostLedger, BTreeMap<String, Value>), PaperSimulatorError> {
        let mut ledger = AverageCostLedger::new();
        let mut realized: BTreeMap<String, (BigDecimal, BigDecimal, bool)> = BTreeMap::new();
        let mut quote_mints = BTreeSet::from(["USD".to_string()]);

        for fill in &self.fills {
            quote_mints.insert(fill.quote_mint.clone());
            match fill.side.as_str() {
                "BUY" => {
                    ledger.buy(
                        &fill.asset_mint,
                        &fill.quantity,
                        &fill.execution_price,
                        &fill.fee,
                        false,
                        &fill.network_cost,
                        Some(&fill.created_at),
                    )?;
                }
                "SELL" => {
                    let tracked = decimal_value(
                        &ledger.snapshot(&fill.asset_mint).quantity,
                        "Tracked quantity",
                        true,
                    )?;
                    let sold = decimal_value(&fill.quantity, "Quantity", false)?;
                    if sold > tracked {
                        let missing = &sold - &tracked;
                        ledger.deposit(
                            &fill.asset_mint,
                            &missing.normalized().to_plain_string(),
                            None,
                            Some(&fill.created_at),
                        )?;
                    }
                    let event = ledger.sell(
                        &fill.asset_mint,
                        &fill.quantity,
                        &fill.execution_price,
                        &fill.fee,
                        false,
                        &fill.network_cost,
                        Some(&fill.created_at),
                    )?;
                    let entry = realized.entry(fill.asset_mint.clone()).or_insert((
                        BigDecimal::zero(),
                        BigDecimal::zero(),
                        true,
                    ));
                    match (event.realized_pnl, event.allocated_cost_basis) {
                        (Some(value), Some(allocated_basis)) => {
                            entry.0 += BigDecimal::from_str(&value).map_err(|_| {
                                PaperSimulatorError::InvalidInput("Invalid P&L result.".to_string())
                            })?;
                            entry.1 += BigDecimal::from_str(&allocated_basis).map_err(|_| {
                                PaperSimulatorError::InvalidInput(
                                    "Invalid realized cost-basis result.".to_string(),
                                )
                            })?;
                        }
                        _ => entry.2 = false,
                    }
                }
                _ => {
                    return Err(PaperSimulatorError::InvalidInput(
                        "Persisted fill has an invalid side.".to_string(),
                    ))
                }
            }
        }

        // Reconcile the reconstructed ledger against actual virtual token balances.
        // Unmatched starting inventory is explicitly assigned unknown basis; it is
        // never treated as a zero-cost acquisition.
        let mut asset_mints: BTreeSet<String> = self
            .fills
            .iter()
            .map(|fill| fill.asset_mint.clone())
            .collect();
        for mint in self.balances.keys() {
            if !quote_mints.contains(mint) {
                asset_mints.insert(mint.clone());
            }
        }
        for mint in asset_mints {
            let actual = self
                .balances
                .get(&mint)
                .cloned()
                .unwrap_or_else(BigDecimal::zero);
            let tracked =
                decimal_value(&ledger.snapshot(&mint).quantity, "Tracked quantity", true)?;
            if actual > tracked {
                let missing = &actual - &tracked;
                ledger.deposit(&mint, &missing.normalized().to_plain_string(), None, None)?;
            } else if actual < tracked {
                let withdrawn = &tracked - &actual;
                ledger.withdrawal(&mint, &withdrawn.normalized().to_plain_string(), None)?;
            }
        }

        let realized_by_mint = realized
            .into_iter()
            .map(|(mint, (value, sold_cost_basis, complete))| {
                (
                    mint,
                    json!({
                        "pnl": if complete { Some(value.to_string()) } else { None },
                        "cost_basis_sold": if complete {
                            Some(sold_cost_basis.to_string())
                        } else {
                            None
                        },
                        "roi_pct": if complete {
                            crate::pnl::roi_percentage(&value, &sold_cost_basis)
                        } else {
                            None
                        },
                        "status": if complete { "calculated" } else { "unknown_cost_basis" },
                        "currency":"USD"
                    }),
                )
            })
            .collect();
        Ok((ledger, realized_by_mint))
    }

    pub fn open_position_mints(&self) -> Result<Vec<String>, PaperSimulatorError> {
        let (ledger, _) = self.rebuild_pnl_ledger()?;
        Ok(ledger
            .open_positions()
            .into_iter()
            .map(|position| position.mint)
            .collect())
    }

    pub fn pnl_summary(&self) -> Result<PaperPnlSummary, PaperSimulatorError> {
        self.pnl_summary_with_market_prices(&BTreeMap::new(), 60, None)
    }

    /// Mark every open virtual token position to market using caller-supplied USD snapshots.
    ///
    /// Missing, stale, future-dated, mismatched, or basis-incomplete inputs are
    /// represented with explicit per-mint statuses; portfolio P&L is null unless
    /// every open position can be valued with a complete average-cost basis.
    pub fn pnl_summary_with_market_prices(
        &self,
        market_prices: &BTreeMap<String, MarketPrice>,
        max_price_age_seconds: u64,
        now: Option<&str>,
    ) -> Result<PaperPnlSummary, PaperSimulatorError> {
        let (ledger, realized_by_mint) = self.rebuild_pnl_ledger()?;
        let mut realized_pnl_total = BigDecimal::zero();
        let mut realized_cost_basis_total = BigDecimal::zero();
        let mut all_realized_complete = true;
        for item in realized_by_mint.values() {
            if item.get("status").and_then(Value::as_str) != Some("calculated") {
                all_realized_complete = false;
                continue;
            }
            let pnl = item
                .get("pnl")
                .and_then(Value::as_str)
                .and_then(|value| BigDecimal::from_str(value).ok());
            let cost_basis = item
                .get("cost_basis_sold")
                .and_then(Value::as_str)
                .and_then(|value| BigDecimal::from_str(value).ok());
            match (pnl, cost_basis) {
                (Some(pnl), Some(cost_basis)) if cost_basis > BigDecimal::zero() => {
                    realized_pnl_total += pnl;
                    realized_cost_basis_total += cost_basis;
                }
                _ => all_realized_complete = false,
            }
        }
        let has_realized_sales = !realized_by_mint.is_empty();
        let realized_status = if !has_realized_sales {
            "no_realized_sells"
        } else if all_realized_complete {
            "calculated"
        } else {
            "incomplete_cost_basis"
        };
        let realized_pnl = if !has_realized_sales || all_realized_complete {
            Some(realized_pnl_total.normalized().to_plain_string())
        } else {
            None
        };
        let realized_cost_basis = if !has_realized_sales || all_realized_complete {
            Some(realized_cost_basis_total.normalized().to_plain_string())
        } else {
            None
        };
        let realized_roi_pct = if has_realized_sales && all_realized_complete {
            crate::pnl::roi_percentage(&realized_pnl_total, &realized_cost_basis_total)
        } else {
            None
        };
        let positions = ledger.open_positions();
        let mut unrealized_by_mint = BTreeMap::new();
        let mut total_pnl = BigDecimal::zero();
        let mut total_market_value = BigDecimal::zero();
        let mut total_cost_basis = BigDecimal::zero();
        let mut all_pnl_calculated = true;
        let mut all_market_values_available = true;
        let mut all_cost_basis_available = true;

        for position in &positions {
            let valuation = ledger.unrealized_pnl(
                &position.mint,
                market_prices.get(&position.mint),
                max_price_age_seconds,
                now,
            )?;
            match valuation.pnl.as_deref() {
                Some(value) => {
                    total_pnl += BigDecimal::from_str(value).map_err(|_| {
                        PaperSimulatorError::InvalidInput(
                            "Invalid unrealized P&L result.".to_string(),
                        )
                    })?;
                }
                None => all_pnl_calculated = false,
            }
            match valuation.market_value.as_deref() {
                Some(value) => {
                    total_market_value += BigDecimal::from_str(value).map_err(|_| {
                        PaperSimulatorError::InvalidInput(
                            "Invalid market-value result.".to_string(),
                        )
                    })?;
                }
                None => all_market_values_available = false,
            }
            match valuation.cost_basis.as_deref() {
                Some(value) => {
                    total_cost_basis += BigDecimal::from_str(value).map_err(|_| {
                        PaperSimulatorError::InvalidInput(
                            "Invalid unrealized cost-basis result.".to_string(),
                        )
                    })?;
                }
                None => all_cost_basis_available = false,
            }
            unrealized_by_mint.insert(position.mint.clone(), serde_json::to_value(valuation)?);
        }

        let has_open_positions = !positions.is_empty();
        let unrealized_pnl = if !has_open_positions || all_pnl_calculated {
            Some(total_pnl.normalized().to_plain_string())
        } else {
            None
        };
        let unrealized_market_value = if !has_open_positions || all_market_values_available {
            Some(total_market_value.normalized().to_plain_string())
        } else {
            None
        };
        let unrealized_cost_basis = if !has_open_positions || all_cost_basis_available {
            Some(total_cost_basis.normalized().to_plain_string())
        } else {
            None
        };
        let unrealized_roi_pct =
            if has_open_positions && all_pnl_calculated && all_cost_basis_available {
                crate::pnl::roi_percentage(&total_pnl, &total_cost_basis)
            } else {
                None
            };
        let unrealized_status = if !has_open_positions {
            "no_open_positions"
        } else if all_pnl_calculated {
            "calculated"
        } else {
            "incomplete_market_valuation"
        };
        let unrealized_note = if unrealized_status == "calculated" {
            "All open token positions have a complete average-cost basis and a fresh, matching USD market price.".to_string()
        } else if unrealized_status == "no_open_positions" {
            "There are no open token positions to mark to market.".to_string()
        } else {
            "Portfolio unrealized P&L is withheld until every open position has a fresh, matching USD price and a complete cost basis; inspect unrealized_by_mint for individual statuses.".to_string()
        };

        Ok(PaperPnlSummary {
            cost_basis_method: "average_cost".to_string(),
            currency: "USD".to_string(),
            realized_by_mint,
            realized_pnl,
            realized_cost_basis,
            realized_roi_pct,
            realized_status: realized_status.to_string(),
            unrealized_by_mint,
            unrealized_pnl,
            unrealized_market_value,
            unrealized_cost_basis,
            unrealized_roi_pct,
            unrealized_status: unrealized_status.to_string(),
            unrealized_note,
        })
    }

    pub fn report(&self) -> Result<Value, PaperSimulatorError> {
        self.report_with_market_prices(&BTreeMap::new(), 60, None)
    }

    pub fn report_with_market_prices(
        &self,
        market_prices: &BTreeMap<String, MarketPrice>,
        max_price_age_seconds: u64,
        now: Option<&str>,
    ) -> Result<Value, PaperSimulatorError> {
        let balances = self
            .balances
            .iter()
            .map(|(mint, amount)| (mint.clone(), json!(amount.to_string())))
            .collect::<Map<_, _>>();
        let mut reserved_balances = Map::new();
        let mut available_balances = Map::new();
        for mint in self.balances.keys() {
            reserved_balances.insert(mint.clone(), json!(self.reserved_balance(mint).to_string()));
            available_balances.insert(
                mint.clone(),
                json!(self.available_balance(mint).to_string()),
            );
        }
        let pnl = self.pnl_summary_with_market_prices(market_prices, max_price_age_seconds, now)?;
        let cash_balance = self
            .balances
            .get("USD")
            .cloned()
            .unwrap_or_else(BigDecimal::zero);
        let mut token_holdings = Vec::new();
        let mut token_value_total = BigDecimal::zero();
        let mut all_holdings_priced = true;

        // Value every non-cash balance independently of acquisition cost basis.
        // A fresh mark can establish market value even when P&L basis is unknown.
        for (mint, quantity) in &self.balances {
            if mint == "USD" || quantity.is_zero() {
                continue;
            }
            let valuation = pnl
                .unrealized_by_mint
                .get(mint)
                .cloned()
                .unwrap_or(Value::Null);
            let market_value = valuation
                .get("market_value")
                .and_then(Value::as_str)
                .map(|value| {
                    BigDecimal::from_str(value).map_err(|_| {
                        PaperSimulatorError::InvalidInput(
                            "Invalid token market value in portfolio report.".to_string(),
                        )
                    })
                })
                .transpose()?;
            if let Some(value) = &market_value {
                token_value_total += value;
            } else {
                all_holdings_priced = false;
            }
            let market_price = market_prices.get(mint);
            let status = valuation
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("price_unavailable");
            token_holdings.push(json!({
                "mint": mint,
                "quantity": quantity.normalized().to_plain_string(),
                "currency": "USD",
                "price_usd": if market_value.is_some() {
                    market_price.map(|price| price.price.normalized().to_plain_string())
                } else {
                    None
                },
                "market_value_usd": market_value.as_ref().map(|value| value.normalized().to_plain_string()),
                "status": status,
                "price_source": valuation.get("price_source").cloned().unwrap_or(Value::Null),
                "price_timestamp": valuation.get("price_timestamp").cloned().unwrap_or(Value::Null),
                "price_age_seconds": valuation.get("price_age_seconds").cloned().unwrap_or(Value::Null)
            }));
        }
        let token_holdings_value = if all_holdings_priced {
            Some(token_value_total)
        } else {
            None
        };
        let portfolio_value = token_holdings_value
            .as_ref()
            .map(|token_value| &cash_balance + token_value);
        let portfolio_value_status = if portfolio_value.is_some() {
            "calculated"
        } else {
            "incomplete_market_valuation"
        };
        let portfolio_value_note = if portfolio_value.is_some() {
            "Virtual USD cash plus every non-cash holding with a fresh, matching USD market price."
        } else {
            "Total value is withheld until every token holding has a fresh, matching USD market price; individual priced holdings remain visible."
        };

        Ok(json!({
            "mode":"PAPER_SIMULATION",
            "simulated":true,
            "real_wallet_balances_included":false,
            "real_trading":false,
            "transaction_broadcast":false,
            "balances":balances,
            "reserved_balances":reserved_balances,
            "available_balances":available_balances,
            "cash_balance_usd":cash_balance.normalized().to_plain_string(),
            "token_holdings_value_usd":token_holdings_value.as_ref().map(|value| value.normalized().to_plain_string()),
            "token_holdings":token_holdings,
            "portfolio_value_usd":portfolio_value.as_ref().map(|value| value.normalized().to_plain_string()),
            "total_portfolio_value_usd":portfolio_value.as_ref().map(|value| value.normalized().to_plain_string()),
            "portfolio_value_status":portfolio_value_status,
            "portfolio_value_note":portfolio_value_note,
            "pending_reservation_count":self.reservations.len(),
            "initial_balance":self.initial_balance,
            "orders":self.orders.values().collect::<Vec<_>>(),
            "fills":self.fills,
            "pnl":pnl
        }))
    }

    /// Always fails. A future live adapter is intentionally outside this crate.
    pub fn assert_paper_only(&self) -> Result<(), crate::safety::LiveExecutionDisabled> {
        block_live_execution()
    }
}

fn set_detail(details: &mut Value, key: &str, value: Value) {
    if !details.is_object() {
        *details = Value::Object(Map::new());
    }
    if let Some(object) = details.as_object_mut() {
        object.insert(key.to_string(), value);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    fn now() -> &'static str {
        "2026-11-09T12:00:00Z"
    }

    fn virtual_cash() -> BTreeMap<String, String> {
        BTreeMap::from([("USD".to_string(), "100".to_string())])
    }

    fn price(mint: &str) -> MarketPrice {
        MarketPrice::new(
            mint,
            "10",
            "USD",
            "test-feed",
            now(),
            Some("50000"),
            Some("test-liquidity".to_string()),
            Some(now().to_string()),
        )
        .unwrap()
    }
    fn mark_price(mint: &str, value: &str, observed_at: &str) -> MarketPrice {
        MarketPrice::new(
            mint,
            value,
            "USD",
            "dexscreener_public_api",
            observed_at,
            Some("25000"),
            Some("dexscreener_public_api".to_string()),
            Some(observed_at.to_string()),
        )
        .unwrap()
    }

    #[test]
    fn unrealized_pnl_uses_fresh_usd_price_and_fee_inclusive_average_cost() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = buy_order(&mut sim, "unrealized-fee-aware-buy");
        let policy = ExecutionPolicy {
            slippage_bps: 0,
            fee_bps: 50,
            network_cost: "0.25".to_string(),
            priority_fee_usd: "0.75".to_string(),
            ..ExecutionPolicy::default()
        };
        let filled = sim
            .execute_order(&id, Some(&price("TOKEN")), now(), &policy, true)
            .unwrap();
        assert_eq!(filled["status"], "FILLED");

        let mark = mark_price("TOKEN", "12", now());
        let prices = BTreeMap::from([("TOKEN".to_string(), mark)]);
        let summary = sim
            .pnl_summary_with_market_prices(&prices, 60, Some(now()))
            .unwrap();

        // 2 tokens cost $20 gross + $0.10 trading fee + $1.00 network fees.
        assert_eq!(summary.unrealized_pnl.as_deref(), Some("2.9"));
        assert_eq!(summary.unrealized_market_value.as_deref(), Some("24"));
        assert_eq!(summary.unrealized_cost_basis.as_deref(), Some("21.1"));
        assert_eq!(summary.unrealized_status, "calculated");
        assert_eq!(summary.unrealized_by_mint["TOKEN"]["status"], "calculated");
        assert_eq!(
            summary.unrealized_by_mint["TOKEN"]["price_source"],
            "dexscreener_public_api"
        );

        let report = sim
            .report_with_market_prices(&prices, 60, Some(now()))
            .unwrap();
        assert_eq!(report["pnl"]["unrealized_pnl"], "2.9");
        assert_eq!(report["real_trading"], false);
        assert_eq!(report["transaction_broadcast"], false);
    }

    #[test]
    fn realized_and_unrealized_roi_use_their_respective_average_cost_bases() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let buy_id = buy_order(&mut sim, "roi-buy");
        let policy = ExecutionPolicy {
            slippage_bps: 0,
            fee_bps: 1_000,
            network_cost: "0".to_string(),
            priority_fee_usd: "0".to_string(),
            ..ExecutionPolicy::default()
        };
        let buy_result = sim
            .execute_order(&buy_id, Some(&price("TOKEN")), now(), &policy, true)
            .unwrap();
        assert_eq!(buy_result["status"], "FILLED");

        let sell_id = sim
            .create_order(CreateOrderRequest {
                signal_id: "roi-partial-sell",
                side: "SELL",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap()["order_id"]
            .as_str()
            .unwrap()
            .to_string();
        let sell_price = MarketPrice::new(
            "TOKEN",
            "16.5",
            "USD",
            "test-feed",
            now(),
            Some("50000"),
            Some("test-liquidity".to_string()),
            Some(now().to_string()),
        )
        .unwrap();
        let sell_result = sim
            .execute_order(&sell_id, Some(&sell_price), now(), &policy, true)
            .unwrap();
        assert_eq!(sell_result["status"], "FILLED");

        // BUY basis = $20 gross + $2 buy fee = $22. Half is allocated
        // to the one token sold ($11). Net SELL proceeds = $16.50 - $1.65
        // fee = $14.85, so realized P&L is $3.85 and realized ROI is 35%.
        let mark = MarketPrice::new(
            "TOKEN",
            "13.2",
            "USD",
            "dexscreener_public_api",
            now(),
            Some("50000"),
            Some("dexscreener_public_api".to_string()),
            Some(now().to_string()),
        )
        .unwrap();
        let prices = BTreeMap::from([("TOKEN".to_string(), mark)]);
        let summary = sim
            .pnl_summary_with_market_prices(&prices, 60, Some(now()))
            .unwrap();

        assert_eq!(summary.realized_pnl.as_deref(), Some("3.85"));
        assert_eq!(summary.realized_cost_basis.as_deref(), Some("11"));
        assert_eq!(summary.realized_roi_pct.as_deref(), Some("35"));
        assert_eq!(summary.realized_status, "calculated");
        assert_eq!(summary.realized_by_mint["TOKEN"]["cost_basis_sold"], "11");
        assert_eq!(summary.realized_by_mint["TOKEN"]["roi_pct"], "35");

        // Remaining token basis is $11. Its mark value is $13.20, so
        // unrealized P&L is $2.20 and unrealized ROI is 20%.
        assert_eq!(summary.unrealized_pnl.as_deref(), Some("2.2"));
        assert_eq!(summary.unrealized_cost_basis.as_deref(), Some("11"));
        assert_eq!(summary.unrealized_roi_pct.as_deref(), Some("20"));
        assert_eq!(summary.unrealized_by_mint["TOKEN"]["roi_pct"], "20");
    }

    #[test]
    fn roi_is_unavailable_when_realized_cost_basis_is_unknown() {
        let mut balances = virtual_cash();
        balances.insert("TOKEN".to_string(), "2".to_string());
        let mut sim = PaperSimulator::in_memory(&balances).unwrap();
        let sell_id = sim
            .create_order(CreateOrderRequest {
                signal_id: "unknown-basis-roi-sell",
                side: "SELL",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap()["order_id"]
            .as_str()
            .unwrap()
            .to_string();
        let result = sim
            .execute_order(
                &sell_id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();
        assert_eq!(result["status"], "FILLED");
        let summary = sim.pnl_summary().unwrap();
        assert_eq!(summary.realized_status, "incomplete_cost_basis");
        assert_eq!(summary.realized_pnl, None);
        assert_eq!(summary.realized_roi_pct, None);
        assert_eq!(
            summary.realized_by_mint["TOKEN"]["status"],
            "unknown_cost_basis"
        );
        assert_eq!(summary.realized_by_mint["TOKEN"]["roi_pct"], Value::Null);
    }

    #[test]
    fn realized_roi_is_unavailable_before_any_sell() {
        let sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let summary = sim.pnl_summary().unwrap();
        assert_eq!(summary.realized_status, "no_realized_sells");
        assert_eq!(summary.realized_pnl.as_deref(), Some("0"));
        assert_eq!(summary.realized_cost_basis.as_deref(), Some("0"));
        assert_eq!(summary.realized_roi_pct, None);
    }

    #[test]
    fn unknown_starting_token_inventory_has_market_value_but_no_fabricated_pnl() {
        let mut balances = virtual_cash();
        balances.insert("TOKEN".to_string(), "5".to_string());
        let sim = PaperSimulator::in_memory(&balances).unwrap();
        let prices = BTreeMap::from([("TOKEN".to_string(), mark_price("TOKEN", "10", now()))]);

        assert_eq!(
            sim.open_position_mints().unwrap(),
            vec!["TOKEN".to_string()]
        );
        let summary = sim
            .pnl_summary_with_market_prices(&prices, 60, Some(now()))
            .unwrap();
        assert_eq!(summary.unrealized_status, "incomplete_market_valuation");
        assert_eq!(summary.unrealized_pnl, None);
        assert_eq!(summary.unrealized_market_value.as_deref(), Some("50"));
        assert_eq!(summary.unrealized_cost_basis, None);
        assert_eq!(
            summary.unrealized_by_mint["TOKEN"]["status"],
            "unknown_cost_basis"
        );
        assert_eq!(summary.unrealized_by_mint["TOKEN"]["market_value"], "50");
        assert_eq!(summary.unrealized_by_mint["TOKEN"]["pnl"], Value::Null);
    }

    #[test]
    fn stale_or_missing_token_prices_withhold_portfolio_unrealized_total() {
        let mut balances = virtual_cash();
        balances.insert("TOKEN_A".to_string(), "1".to_string());
        balances.insert("TOKEN_B".to_string(), "2".to_string());
        let sim = PaperSimulator::in_memory(&balances).unwrap();
        let prices = BTreeMap::from([(
            "TOKEN_A".to_string(),
            mark_price("TOKEN_A", "12", "2026-11-09T11:00:00Z"),
        )]);

        let summary = sim
            .pnl_summary_with_market_prices(&prices, 60, Some(now()))
            .unwrap();
        assert_eq!(summary.unrealized_pnl, None);
        assert_eq!(summary.unrealized_market_value, None);
        assert_eq!(
            summary.unrealized_by_mint["TOKEN_A"]["status"],
            "stale_price"
        );
        assert_eq!(
            summary.unrealized_by_mint["TOKEN_B"]["status"],
            "price_unavailable"
        );
    }

    #[test]
    fn future_dated_market_price_is_not_treated_as_fresh() {
        let mut balances = virtual_cash();
        balances.insert("TOKEN".to_string(), "1".to_string());
        let sim = PaperSimulator::in_memory(&balances).unwrap();
        let prices = BTreeMap::from([(
            "TOKEN".to_string(),
            mark_price("TOKEN", "12", "2026-11-09T12:00:10Z"),
        )]);

        let summary = sim
            .pnl_summary_with_market_prices(&prices, 60, Some(now()))
            .unwrap();
        assert_eq!(
            summary.unrealized_by_mint["TOKEN"]["status"],
            "future_price"
        );
        assert_eq!(summary.unrealized_pnl, None);
    }

    #[test]
    fn empty_portfolio_reports_zero_unrealized_pnl_without_market_data() {
        let sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let summary = sim.pnl_summary().unwrap();
        assert_eq!(summary.unrealized_status, "no_open_positions");
        assert_eq!(summary.unrealized_pnl.as_deref(), Some("0"));
        assert_eq!(summary.unrealized_market_value.as_deref(), Some("0"));
    }

    fn buy_order(sim: &mut PaperSimulator, signal: &str) -> String {
        sim.create_order(CreateOrderRequest {
            signal_id: signal,
            side: "BUY",
            asset_mint: "TOKEN",
            quantity: "1",
            quote_mint: "USD",
            created_at: now(),
            details: Some(json!({
                "target_notional_usd":"20","origin":"AUTOMATIC_WALLET_COPY"
            })),
        })
        .unwrap()["order_id"]
            .as_str()
            .unwrap()
            .to_string()
    }

    fn budget_buy_order(sim: &mut PaperSimulator, signal: &str, budget: &str) -> String {
        sim.create_order(CreateOrderRequest {
            signal_id: signal,
            side: "BUY",
            asset_mint: "TOKEN",
            quantity: "1",
            quote_mint: "USD",
            created_at: now(),
            details: Some(json!({
                "target_budget_usd":budget,
                "target_budget_semantics":"ALL_IN_USD_BUDGET_INCLUDING_SLIPPAGE_FEES_AND_NETWORK_COST",
                "origin":"AUTOMATIC_WALLET_COPY"
            })),
        })
        .unwrap()["order_id"]
            .as_str()
            .unwrap()
            .to_string()
    }

    #[test]
    fn configurable_trading_network_and_priority_fees_are_accounted_and_persisted() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("configured-fees.db");
        let store = SignatureStore::open(&path).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-configured-fees";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let order_id;
        {
            let mut sim = PaperSimulator::open(&path, &virtual_cash()).unwrap();
            let created = sim
                .create_order_with_commit_lease(
                    automatic_copy_order_request("configured-fee-order", now_epoch),
                    &lease,
                )
                .unwrap();
            order_id = created["order_id"].as_str().unwrap().to_string();
            let policy = ExecutionPolicy {
                fee_bps: 50,
                network_cost: "0.25".to_string(),
                priority_fee_usd: "0.75".to_string(),
                ..ExecutionPolicy::default()
            };

            let result = sim
                .execute_order_with_commit_lease(
                    &order_id,
                    Some(&price("TOKEN")),
                    now(),
                    &policy,
                    true,
                    &lease,
                )
                .unwrap();
            assert_eq!(result["status"], "FILLED");

            let fill = &sim.fills()[0];
            assert_eq!(
                BigDecimal::from_str(&fill.gross_quote).unwrap(),
                BigDecimal::from_str("20.1").unwrap()
            );
            assert_eq!(
                BigDecimal::from_str(&fill.fee).unwrap(),
                BigDecimal::from_str("0.1005").unwrap()
            );
            assert_eq!(
                BigDecimal::from_str(&fill.base_network_fee).unwrap(),
                BigDecimal::from_str("0.25").unwrap()
            );
            assert_eq!(
                BigDecimal::from_str(&fill.priority_fee).unwrap(),
                BigDecimal::from_str("0.75").unwrap()
            );
            assert_eq!(
                BigDecimal::from_str(&fill.network_cost).unwrap(),
                BigDecimal::from(1)
            );
            assert_eq!(
                BigDecimal::from_str(&fill.net_quote).unwrap(),
                BigDecimal::from_str("21.2005").unwrap()
            );
            assert_eq!(sim.orders()[&order_id].details["trading_fee_bps"], 50);
            assert_eq!(
                sim.orders()[&order_id].details["base_network_fee_usd"],
                "0.25"
            );
            assert_eq!(sim.orders()[&order_id].details["priority_fee_usd"], "0.75");
        }

        let recovered = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        let fill = &recovered.fills()[0];
        assert_eq!(fill.order_id, order_id);
        assert_eq!(fill.base_network_fee, "0.25");
        assert_eq!(fill.priority_fee, "0.75");
        assert_eq!(fill.network_cost, "1");
        assert_eq!(recovered.orders()[&order_id].status, "FILLED");
    }

    #[test]
    fn invalid_priority_fee_rejects_order_and_releases_its_reservation() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = budget_buy_order(&mut sim, "invalid-priority-fee", "20");
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::from(20));

        let policy = ExecutionPolicy {
            priority_fee_usd: "-0.01".to_string(),
            ..ExecutionPolicy::default()
        };
        let result = sim
            .execute_order(&id, Some(&price("TOKEN")), now(), &policy, true)
            .unwrap();

        assert_eq!(result["status"], "REJECTED");
        assert!(result["reason"].as_str().unwrap().contains("priority fee"));
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::zero());
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(100));
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn existing_simulated_fills_schema_is_migrated_with_fee_breakdown_columns() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("legacy-fills.db");
        {
            let connection = Connection::open(&path).unwrap();
            connection
                .execute_batch(
                    "CREATE TABLE simulated_fills(
                        fill_id TEXT PRIMARY KEY,
                        order_id TEXT NOT NULL UNIQUE,
                        asset_mint TEXT NOT NULL,
                        quantity TEXT NOT NULL,
                        reference_price TEXT NOT NULL,
                        execution_price TEXT NOT NULL,
                        gross_quote TEXT NOT NULL,
                        fee TEXT NOT NULL,
                        network_cost TEXT NOT NULL,
                        net_quote TEXT NOT NULL,
                        currency TEXT NOT NULL,
                        price_source TEXT NOT NULL,
                        price_timestamp TEXT NOT NULL,
                        price_age_seconds INTEGER NOT NULL,
                        slippage_bps INTEGER NOT NULL,
                        created_at TEXT NOT NULL
                    );",
                )
                .unwrap();
        }

        let sim = PaperSimulator::open(&path, &virtual_cash()).unwrap();
        assert!(sim.fills().is_empty());

        let connection = Connection::open(&path).unwrap();
        let base_fee_exists: bool = connection
            .query_row(
                "SELECT EXISTS(
                    SELECT 1 FROM pragma_table_info('simulated_fills')
                    WHERE name='base_network_fee'
                )",
                [],
                |row| row.get(0),
            )
            .unwrap();
        let priority_fee_exists: bool = connection
            .query_row(
                "SELECT EXISTS(
                    SELECT 1 FROM pragma_table_info('simulated_fills')
                    WHERE name='priority_fee'
                )",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert!(base_fee_exists);
        assert!(priority_fee_exists);
    }

    #[test]
    fn fills_a_paper_buy_with_decimal_accounting() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = buy_order(&mut sim, "signal-1");
        let result = sim
            .execute_order(
                &id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();
        assert_eq!(result["status"], "FILLED");
        assert_eq!(
            sim.balances()["USD"],
            BigDecimal::from_str("79.8799").unwrap()
        );
        assert_eq!(sim.balances()["TOKEN"], BigDecimal::from(2));
        assert_eq!(sim.fills().len(), 1);
        assert_eq!(result["transaction_broadcast"], false);
    }

    #[test]
    fn all_in_buy_budget_covers_slippage_fees_and_network_cost_without_overspend() {
        let mut balances = virtual_cash();
        balances.insert("USD".to_string(), "20".to_string());
        let mut sim = PaperSimulator::in_memory(&balances).unwrap();
        let id = budget_buy_order(&mut sim, "all-in-budget", "20");
        let result = sim
            .execute_order(
                &id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();
        assert_eq!(result["status"], "FILLED");
        let fill = &sim.fills()[0];
        let spent = BigDecimal::from_str(&fill.gross_quote).unwrap()
            + BigDecimal::from_str(&fill.fee).unwrap()
            + BigDecimal::from_str(&fill.network_cost).unwrap();
        let budget = BigDecimal::from(20);
        let unspent = &budget - &spent;
        assert!(unspent >= BigDecimal::zero());
        assert!(unspent < BigDecimal::from_str("0.00000000000000002").unwrap());
        assert_eq!(sim.balances()["USD"], unspent);
        assert!(BigDecimal::from_str(&fill.quantity).unwrap() < 2);
        assert_eq!(
            sim.orders()[&id].details["asset_quantity_step"],
            "0.000000000000000001"
        );
        assert_eq!(
            BigDecimal::from_str(
                sim.orders()[&id].details["buy_budget_used_usd"]
                    .as_str()
                    .unwrap()
            )
            .unwrap(),
            spent
        );
    }

    #[test]
    fn all_in_buy_budget_rejects_invalid_or_unaffordable_budget_without_fill() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = budget_buy_order(&mut sim, "oversized-budget", "101");
        let result = sim
            .execute_order(
                &id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();
        assert_eq!(result["status"], "REJECTED");
        assert!(sim.fills().is_empty());
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));

        let invalid = sim
            .create_order(CreateOrderRequest {
                signal_id: "invalid-budget",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: Some(json!({"target_budget_usd":true})),
            })
            .unwrap();
        let invalid_id = invalid["order_id"].as_str().unwrap();
        let rejected = sim
            .execute_order(
                invalid_id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();
        assert_eq!(rejected["status"], "REJECTED");
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn all_in_buy_quantity_is_rounded_down_to_token_atomic_units() {
        let mut balances = virtual_cash();
        balances.insert("USD".to_string(), "20".to_string());
        let mut sim = PaperSimulator::in_memory(&balances).unwrap();
        let order = sim
            .create_order(CreateOrderRequest {
                signal_id: "atomic-unit-rounding",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: Some(json!({
                    "target_budget_usd":"20",
                    "asset_quantity_step":"0.1",
                    "minimum_order_quantity":"0.1"
                })),
            })
            .unwrap();
        let id = order["order_id"].as_str().unwrap();
        let result = sim
            .execute_order(
                id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();

        assert_eq!(result["status"], "FILLED");
        assert_eq!(sim.fills()[0].quantity, "1.9");
        let spent = BigDecimal::from_str(&sim.fills()[0].gross_quote).unwrap()
            + BigDecimal::from_str(&sim.fills()[0].fee).unwrap()
            + BigDecimal::from_str(&sim.fills()[0].network_cost).unwrap();
        assert!(spent <= 20);
        assert_eq!(sim.balances()["USD"], BigDecimal::from(20) - spent);
    }

    #[test]
    fn orders_below_minimum_usd_value_are_rejected_without_balance_changes() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let order = sim
            .create_order(CreateOrderRequest {
                signal_id: "below-minimum-usd",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "0.05",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap();
        let id = order["order_id"].as_str().unwrap();
        let result = sim
            .execute_order(
                id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();

        assert_eq!(result["status"], "REJECTED");
        assert!(result["reason"].as_str().unwrap().contains("minimum USD"));
        assert_eq!(sim.orders()[id].status, "REJECTED");
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn orders_below_minimum_token_quantity_are_rejected_before_fill() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let order = sim
            .create_order(CreateOrderRequest {
                signal_id: "below-minimum-quantity",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: Some(json!({
                    "target_budget_usd":"2",
                    "minimum_order_quantity":"0.2"
                })),
            })
            .unwrap();
        let id = order["order_id"].as_str().unwrap();
        let result = sim
            .execute_order(
                id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();

        assert_eq!(result["status"], "REJECTED");
        assert!(result["reason"]
            .as_str()
            .unwrap()
            .contains("minimum token quantity"));
        assert_eq!(sim.orders()[id].status, "REJECTED");
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn malformed_order_budget_and_minimum_constraints_are_persistently_rejected() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        for (signal, details) in [
            (
                "malformed-budget",
                json!({"target_budget_usd":"not-a-number"}),
            ),
            (
                "malformed-minimum-value",
                json!({"minimum_order_value_usd":true}),
            ),
            (
                "malformed-minimum-quantity",
                json!({"minimum_order_quantity":"-0.1"}),
            ),
        ] {
            let order = sim
                .create_order(CreateOrderRequest {
                    signal_id: signal,
                    side: "BUY",
                    asset_mint: "TOKEN",
                    quantity: "1",
                    quote_mint: "USD",
                    created_at: now(),
                    details: Some(details),
                })
                .unwrap();
            let id = order["order_id"].as_str().unwrap();
            let result = sim
                .execute_order(
                    id,
                    Some(&price("TOKEN")),
                    now(),
                    &ExecutionPolicy::default(),
                    true,
                )
                .unwrap();
            assert_eq!(result["status"], "REJECTED", "{signal}");
            assert_eq!(sim.orders()[id].status, "REJECTED", "{signal}");
        }
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn invalid_execution_policy_minimum_is_rejected_without_fill() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = buy_order(&mut sim, "invalid-minimum-policy");
        let policy = ExecutionPolicy {
            min_order_value_usd: "NaN".to_string(),
            ..ExecutionPolicy::default()
        };
        let result = sim
            .execute_order(&id, Some(&price("TOKEN")), now(), &policy, true)
            .unwrap();

        assert_eq!(result["status"], "REJECTED");
        assert!(sim.fills().is_empty());
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));
    }

    #[test]
    fn duplicate_signal_cannot_create_a_second_order() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let first = buy_order(&mut sim, "same-signal");
        let second = sim
            .create_order(CreateOrderRequest {
                signal_id: "same-signal",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap();
        assert_eq!(second["status"], "DUPLICATE");
        assert_eq!(sim.orders().len(), 1);
        assert!(!first.is_empty());
    }

    #[test]
    fn stale_price_waits_without_fabricating_a_fill() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = buy_order(&mut sim, "stale-price");
        let stale = MarketPrice::new(
            "TOKEN",
            "10",
            "USD",
            "test-feed",
            "2026-11-09T11:58:00Z",
            Some("50000"),
            Some("test-liquidity".to_string()),
            Some(now().to_string()),
        )
        .unwrap();
        let outcome = sim
            .execute_order(&id, Some(&stale), now(), &ExecutionPolicy::default(), true)
            .unwrap();
        assert_eq!(outcome["status"], "WAITING_FOR_MARKET_DATA");
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn sell_cannot_exceed_virtual_token_balance() {
        let mut balances = virtual_cash();
        balances.insert("TOKEN".to_string(), "1".to_string());
        let mut sim = PaperSimulator::in_memory(&balances).unwrap();
        let order = sim
            .create_order(CreateOrderRequest {
                signal_id: "sell-too-much",
                side: "SELL",
                asset_mint: "TOKEN",
                quantity: "2",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap();
        let id = order["order_id"].as_str().unwrap();
        let result = sim
            .execute_order(
                id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
            )
            .unwrap();
        assert_eq!(result["status"], "REJECTED");
        assert_eq!(sim.balances()["TOKEN"].to_string(), "1");
        assert!(sim.fills().is_empty());
    }

    #[test]
    fn pending_buy_reservations_prevent_double_spending_available_usd() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let first = budget_buy_order(&mut sim, "reserve-buy-60", "60");

        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::from(60));
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(40));
        assert_eq!(sim.orders()[&first].status, "CREATED");

        let second = budget_buy_order(&mut sim, "reserve-buy-50", "50");
        assert_eq!(sim.orders()[&second].status, "REJECTED");
        assert!(sim.orders()[&second]
            .reason
            .as_deref()
            .unwrap()
            .contains("Insufficient available virtual balance"));
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::from(60));
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(40));
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));

        let final_order = budget_buy_order(&mut sim, "reserve-buy-40", "40");
        assert_eq!(sim.orders()[&final_order].status, "CREATED");
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::from(100));
        assert_eq!(sim.available_balance("USD"), BigDecimal::zero());
    }

    #[test]
    fn pending_sell_reservations_prevent_double_spending_token_balance() {
        let mut balances = virtual_cash();
        balances.insert("TOKEN".to_string(), "10".to_string());
        let mut sim = PaperSimulator::in_memory(&balances).unwrap();

        let first = sim
            .create_order(CreateOrderRequest {
                signal_id: "reserve-sell-7",
                side: "SELL",
                asset_mint: "TOKEN",
                quantity: "7",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap();
        let first_id = first["order_id"].as_str().unwrap();

        assert_eq!(sim.reserved_balance("TOKEN"), BigDecimal::from(7));
        assert_eq!(sim.available_balance("TOKEN"), BigDecimal::from(3));

        let second = sim
            .create_order(CreateOrderRequest {
                signal_id: "reserve-sell-4",
                side: "SELL",
                asset_mint: "TOKEN",
                quantity: "4",
                quote_mint: "USD",
                created_at: now(),
                details: None,
            })
            .unwrap();
        let second_id = second["order_id"].as_str().unwrap();

        assert_eq!(sim.orders()[first_id].status, "CREATED");
        assert_eq!(sim.orders()[second_id].status, "REJECTED");
        assert_eq!(sim.balances()["TOKEN"], BigDecimal::from(10));
        assert_eq!(sim.reserved_balance("TOKEN"), BigDecimal::from(7));
        assert_eq!(sim.available_balance("TOKEN"), BigDecimal::from(3));
    }

    #[test]
    fn cancellation_and_rejection_release_pending_order_reservations() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let cancelled_id = budget_buy_order(&mut sim, "cancel-reservation", "40");
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(60));

        let cancelled = sim.cancel_order(&cancelled_id).unwrap();
        assert_eq!(cancelled["status"], "CANCELLED");
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::zero());
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(100));
        assert_eq!(
            sim.orders()[&cancelled_id].details["reservation_state"],
            "RELEASED"
        );

        let rejected_id = budget_buy_order(&mut sim, "reject-reservation", "40");
        let invalid_policy = ExecutionPolicy {
            min_order_value_usd: "NaN".to_string(),
            ..ExecutionPolicy::default()
        };
        let rejected = sim
            .execute_order(
                &rejected_id,
                Some(&price("TOKEN")),
                now(),
                &invalid_policy,
                true,
            )
            .unwrap();
        assert_eq!(rejected["status"], "REJECTED");
        assert_eq!(sim.reserved_balance("USD"), BigDecimal::zero());
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(100));
        assert_eq!(
            sim.orders()[&rejected_id].details["reservation_state"],
            "RELEASED"
        );
    }

    #[test]
    fn reservations_survive_restart_and_are_consumed_atomically_with_fill() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("reservations.db");
        let store = SignatureStore::open(&path).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-reservations";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let order_id;
        {
            let mut sim = PaperSimulator::open(&path, &virtual_cash()).unwrap();
            let created = sim
                .create_order_with_commit_lease(
                    budget_automatic_copy_order_request("restart-reservation", "50", now_epoch),
                    &lease,
                )
                .unwrap();
            order_id = created["order_id"].as_str().unwrap().to_string();
            assert_eq!(sim.reserved_balance("USD"), BigDecimal::from(50));
            assert_eq!(sim.available_balance("USD"), BigDecimal::from(50));
        }

        {
            let mut sim = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
            assert_eq!(sim.reserved_balance("USD"), BigDecimal::from(50));
            assert_eq!(sim.available_balance("USD"), BigDecimal::from(50));

            let result = sim
                .execute_order_with_commit_lease(
                    &order_id,
                    Some(&price("TOKEN")),
                    now(),
                    &ExecutionPolicy::default(),
                    true,
                    &lease,
                )
                .unwrap();
            assert_eq!(result["status"], "FILLED");
            assert_eq!(sim.reserved_balance("USD"), BigDecimal::zero());
            assert_eq!(sim.available_balance("USD"), sim.balances()["USD"]);
            assert_eq!(sim.fills().len(), 1);
        }

        let recovered = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        assert_eq!(recovered.reserved_balance("USD"), BigDecimal::zero());
        assert_eq!(recovered.orders()[&order_id].status, "FILLED");
        assert_eq!(recovered.fills().len(), 1);
    }

    #[test]
    fn separate_simulator_instances_cannot_reserve_the_same_virtual_cash() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("concurrent-reservations.db");
        let store = SignatureStore::open(&path).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-reservations-race";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let mut first = PaperSimulator::open(&path, &virtual_cash()).unwrap();
        let mut second = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();

        let first_order = first
            .create_order_with_commit_lease(
                budget_automatic_copy_order_request("instance-one-70", "70", now_epoch),
                &lease,
            )
            .unwrap();
        let first_id = first_order["order_id"].as_str().unwrap().to_string();
        assert_eq!(first.orders()[&first_id].status, "CREATED");

        let second_order = second
            .create_order(CreateOrderRequest {
                signal_id: "instance-two-50",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: Some(json!({"target_budget_usd":"50"})),
            })
            .unwrap();
        let second_id = second_order["order_id"].as_str().unwrap();

        assert_eq!(second.orders()[second_id].status, "REJECTED");
        assert_eq!(first.reserved_balance("USD"), BigDecimal::from(70));
        assert_eq!(first.available_balance("USD"), BigDecimal::from(30));
        assert_eq!(second.reserved_balance("USD"), BigDecimal::from(70));
        assert_eq!(second.available_balance("USD"), BigDecimal::from(30));
        assert_eq!(first.balances()["USD"], BigDecimal::from(100));
    }

    #[test]
    fn stale_simulator_cannot_overwrite_initial_balance_seeded_by_another_instance() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("concurrent-initial-balance.db");
        let mut first = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        let mut stale = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();

        first.set_initial_virtual_balance("100", "USD").unwrap();
        assert!(stale.set_initial_virtual_balance("200", "USD").is_err());
        stale.set_initial_virtual_balance("100", "USD").unwrap();
        assert_eq!(stale.balances["USD"], BigDecimal::from(100));

        let reopened = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        assert_eq!(reopened.balances["USD"], BigDecimal::from(100));
    }

    #[test]
    fn initial_balance_seed_refuses_to_overwrite_an_existing_uninitialized_balance() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("existing-balance-without-meta.db");
        let mut simulator = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        {
            let connection = Connection::open(&path).unwrap();
            connection
                .execute(
                    "INSERT INTO simulator_balances(mint,amount) VALUES('USD','50')",
                    [],
                )
                .unwrap();
        }

        assert!(simulator.set_initial_virtual_balance("100", "USD").is_err());
        let reopened = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        assert_eq!(reopened.balances["USD"], BigDecimal::from(50));
    }

    #[test]
    fn virtual_balance_cannot_be_set_below_pending_reservations() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let _id = budget_buy_order(&mut sim, "protect-virtual-balance", "60");
        assert!(sim.set_virtual_balance("50", "USD").is_err());
        assert_eq!(sim.balances()["USD"], BigDecimal::from(100));
        assert_eq!(sim.available_balance("USD"), BigDecimal::from(40));
    }

    #[test]
    fn restart_recovers_order_balances_and_fill() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("paper.db");
        let store = SignatureStore::open(&path).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-restart";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let id;
        {
            let mut sim = PaperSimulator::open(&path, &virtual_cash()).unwrap();
            let created = sim
                .create_order_with_commit_lease(
                    automatic_copy_order_request("restart-signal", now_epoch),
                    &lease,
                )
                .unwrap();
            id = created["order_id"].as_str().unwrap().to_string();
            sim.execute_order_with_commit_lease(
                &id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
                &lease,
            )
            .unwrap();
        }
        let sim = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        assert_eq!(sim.orders()[&id].status, "FILLED");
        assert_eq!(sim.fills().len(), 1);
        assert_eq!(sim.balances()["TOKEN"], BigDecimal::from(2));
    }

    #[test]
    fn portfolio_valuation_includes_cash_and_token_market_value_without_cost_basis() {
        let balances = BTreeMap::from([
            ("USD".to_string(), "100".to_string()),
            ("TOKEN".to_string(), "2".to_string()),
        ]);
        let sim = PaperSimulator::in_memory(&balances).unwrap();
        let prices = BTreeMap::from([("TOKEN".to_string(), mark_price("TOKEN", "12", now()))]);
        let report = sim
            .report_with_market_prices(&prices, 60, Some(now()))
            .unwrap();

        assert_eq!(report["cash_balance_usd"], "100");
        assert_eq!(report["token_holdings_value_usd"], "24");
        assert_eq!(report["portfolio_value_usd"], "124");
        assert_eq!(report["total_portfolio_value_usd"], "124");
        assert_eq!(report["portfolio_value_status"], "calculated");
        assert_eq!(report["token_holdings"][0]["mint"], "TOKEN");
        assert_eq!(report["token_holdings"][0]["quantity"], "2");
        assert_eq!(report["token_holdings"][0]["price_usd"], "12");
        assert_eq!(report["token_holdings"][0]["market_value_usd"], "24");
        // Market value is valid even though this starting inventory has no known basis.
        assert_eq!(report["token_holdings"][0]["status"], "unknown_cost_basis");
    }

    #[test]
    fn portfolio_total_is_withheld_when_any_token_price_is_missing_or_stale() {
        let balances = BTreeMap::from([
            ("USD".to_string(), "100".to_string()),
            ("TOKEN_A".to_string(), "2".to_string()),
            ("TOKEN_B".to_string(), "3".to_string()),
        ]);
        let sim = PaperSimulator::in_memory(&balances).unwrap();
        let prices = BTreeMap::from([("TOKEN_A".to_string(), mark_price("TOKEN_A", "12", now()))]);
        let report = sim
            .report_with_market_prices(&prices, 60, Some(now()))
            .unwrap();

        assert_eq!(report["cash_balance_usd"], "100");
        assert_eq!(report["token_holdings"].as_array().unwrap().len(), 2);
        assert_eq!(report["token_holdings_value_usd"], Value::Null);
        assert_eq!(report["portfolio_value_usd"], Value::Null);
        assert_eq!(
            report["portfolio_value_status"],
            "incomplete_market_valuation"
        );
        assert_eq!(report["token_holdings"][0]["market_value_usd"], "24");
        assert_eq!(report["token_holdings"][1]["market_value_usd"], Value::Null);
        assert_eq!(report["token_holdings"][1]["status"], "price_unavailable");
    }

    #[test]
    fn cash_only_portfolio_has_zero_token_value_and_total_equals_cash() {
        let balances = BTreeMap::from([("USD".to_string(), "7.25".to_string())]);
        let sim = PaperSimulator::in_memory(&balances).unwrap();
        let report = sim.report().unwrap();

        assert_eq!(report["cash_balance_usd"], "7.25");
        assert_eq!(report["token_holdings_value_usd"], "0");
        assert_eq!(report["portfolio_value_usd"], "7.25");
        assert_eq!(report["portfolio_value_status"], "calculated");
        assert!(report["token_holdings"].as_array().unwrap().is_empty());
    }

    const COMMIT_TEST_WALLET: &str = "11111111111111111111111111111111";

    fn current_epoch() -> i64 {
        chrono::Utc::now().timestamp()
    }

    fn automatic_copy_order_request<'a>(
        signal: &'a str,
        source_block_time: i64,
    ) -> CreateOrderRequest<'a> {
        CreateOrderRequest {
            signal_id: signal,
            side: "BUY",
            asset_mint: "TOKEN",
            quantity: "1",
            quote_mint: "USD",
            created_at: now(),
            details: Some(json!({
                "target_notional_usd":"20",
                "origin":"AUTOMATIC_WALLET_COPY",
                "source_wallet":COMMIT_TEST_WALLET,
                "source_block_time":source_block_time
            })),
        }
    }

    fn budget_automatic_copy_order_request<'a>(
        signal: &'a str,
        budget: &'a str,
        source_block_time: i64,
    ) -> CreateOrderRequest<'a> {
        CreateOrderRequest {
            signal_id: signal,
            side: "BUY",
            asset_mint: "TOKEN",
            quantity: "1",
            quote_mint: "USD",
            created_at: now(),
            details: Some(json!({
                "target_budget_usd":budget,
                "origin":"AUTOMATIC_WALLET_COPY",
                "source_wallet":COMMIT_TEST_WALLET,
                "source_block_time":source_block_time
            })),
        }
    }

    #[test]
    fn reopening_preserves_terminal_reservation_evidence_without_counting_it() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("terminal-reservation-evidence.db");
        let terminal_order_id;
        {
            let mut simulator = PaperSimulator::open(&path, &virtual_cash()).unwrap();
            let created = simulator
                .create_order(CreateOrderRequest {
                    signal_id: "terminal-reservation-evidence",
                    side: "BUY",
                    asset_mint: "TOKEN",
                    quantity: "1",
                    quote_mint: "USD",
                    created_at: now(),
                    details: Some(json!({"target_budget_usd":"90"})),
                })
                .unwrap();
            terminal_order_id = created["order_id"].as_str().unwrap().to_string();
            assert_eq!(simulator.reserved_balance("USD"), BigDecimal::from(90));
        }

        {
            let connection = Connection::open(&path).unwrap();
            let changed = connection
                .execute(
                    "UPDATE simulated_orders SET status='CANCELLED' WHERE order_id=?1",
                    [&terminal_order_id],
                )
                .unwrap();
            assert_eq!(changed, 1);
            let retained: i64 = connection
                .query_row(
                    "SELECT COUNT(*) FROM simulator_reservations WHERE order_id=?1",
                    [&terminal_order_id],
                    |row| row.get(0),
                )
                .unwrap();
            assert_eq!(retained, 1);
        }

        let mut reopened = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        assert_eq!(reopened.orders()[&terminal_order_id].status, "CANCELLED");
        assert_eq!(reopened.reserved_balance("USD"), BigDecimal::zero());

        let next = reopened
            .create_order(CreateOrderRequest {
                signal_id: "active-order-after-terminal-reservation",
                side: "BUY",
                asset_mint: "TOKEN",
                quantity: "1",
                quote_mint: "USD",
                created_at: now(),
                details: Some(json!({"target_budget_usd":"20"})),
            })
            .unwrap();
        assert_eq!(next["status"], "CREATED");
        assert_eq!(reopened.reserved_balance("USD"), BigDecimal::from(20));

        let connection = Connection::open(&path).unwrap();
        let retained: i64 = connection
            .query_row(
                "SELECT COUNT(*) FROM simulator_reservations WHERE order_id=?1",
                [&terminal_order_id],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(retained, 1);
    }

    #[test]
    fn persistent_automatic_copy_order_requires_live_same_database_lease() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("shared-paper-signature.db");
        let store = SignatureStore::open(&path).unwrap();
        let mut simulator = PaperSimulator::open(&path, &virtual_cash()).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-a";

        assert!(matches!(
            simulator.create_order(automatic_copy_order_request(
                "copy-lease-required",
                now_epoch
            )),
            Err(PaperSimulatorError::CommitLeaseRequired)
        ));
        assert!(simulator.orders().is_empty());

        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let created = simulator
            .create_order_with_commit_lease(
                automatic_copy_order_request("copy-lease-required", now_epoch),
                &lease,
            )
            .unwrap();
        assert_eq!(created["status"], "CREATED");
        assert_eq!(simulator.orders().len(), 1);
    }

    #[test]
    fn persistent_automatic_copy_fill_rejects_lost_owner_then_commits_with_current_owner() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("shared-fill-lease.db");
        let store = SignatureStore::open(&path).unwrap();
        let mut simulator = PaperSimulator::open(&path, &virtual_cash()).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-a";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let created = simulator
            .create_order_with_commit_lease(
                automatic_copy_order_request("copy-fill-lease", now_epoch),
                &lease,
            )
            .unwrap();
        let order_id = created["order_id"].as_str().unwrap();
        let starting_cash = simulator.balances()["USD"].clone();

        assert!(matches!(
            simulator.execute_order(
                order_id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true
            ),
            Err(PaperSimulatorError::CommitLeaseRequired)
        ));
        assert!(simulator.fills().is_empty());

        let connection = Connection::open(&path).unwrap();
        connection
            .execute(
                "UPDATE monitor_leases SET owner='successor',expires_at=?1 WHERE scope=?2",
                params![now_epoch + 90, scope],
            )
            .unwrap();
        assert!(matches!(
            simulator.execute_order_with_commit_lease(
                order_id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
                &lease,
            ),
            Err(PaperSimulatorError::MonitorLeaseLost)
        ));
        assert!(simulator.fills().is_empty());
        assert_eq!(simulator.balances()["USD"], starting_cash);
        assert_eq!(simulator.orders()[order_id].status, "CREATED");

        connection
            .execute(
                "UPDATE monitor_leases SET owner=?1,expires_at=?2 WHERE scope=?3",
                params![owner, current_epoch() + 20, scope],
            )
            .unwrap();
        let filled = simulator
            .execute_order_with_commit_lease(
                order_id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
                &lease,
            )
            .unwrap();
        assert_eq!(filled["status"], "FILLED");
        assert_eq!(simulator.fills().len(), 1);
        let expiry: i64 = connection
            .query_row(
                "SELECT expires_at FROM monitor_leases WHERE scope=?1",
                [&scope],
                |row| row.get(0),
            )
            .unwrap();
        assert!(expiry >= current_epoch() + 80);
    }

    #[test]
    fn persistent_automatic_copy_fill_rechecks_source_freshness_inside_commit_transaction() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("stale-source-commit.db");
        let store = SignatureStore::open(&path).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-a";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();
        let order_id;
        {
            let mut simulator = PaperSimulator::open(&path, &virtual_cash()).unwrap();
            let created = simulator
                .create_order_with_commit_lease(
                    automatic_copy_order_request("stale-at-commit", now_epoch),
                    &lease,
                )
                .unwrap();
            order_id = created["order_id"].as_str().unwrap().to_string();
        }

        let connection = Connection::open(&path).unwrap();
        let details_json: String = connection
            .query_row(
                "SELECT details_json FROM simulated_orders WHERE order_id=?1",
                [&order_id],
                |row| row.get(0),
            )
            .unwrap();
        let mut details: Value = serde_json::from_str(&details_json).unwrap();
        details["source_block_time"] = json!(now_epoch - 61);
        connection
            .execute(
                "UPDATE simulated_orders SET details_json=?1 WHERE order_id=?2",
                params![serde_json::to_string(&details).unwrap(), order_id],
            )
            .unwrap();

        let mut simulator = PaperSimulator::open(&path, &BTreeMap::new()).unwrap();
        let lease_expiry = current_epoch() + 20;
        connection
            .execute(
                "UPDATE monitor_leases SET expires_at=?1 WHERE scope=?2",
                params![lease_expiry, scope],
            )
            .unwrap();
        let starting_cash = simulator.balances()["USD"].clone();
        assert!(matches!(
            simulator.execute_order_with_commit_lease(
                &order_id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                true,
                &lease,
            ),
            Err(PaperSimulatorError::SourceStale)
        ));
        assert!(simulator.fills().is_empty());
        assert_eq!(simulator.balances()["USD"], starting_cash);
        assert_eq!(simulator.orders()[&order_id].status, "CREATED");
        let expiry: i64 = connection
            .query_row(
                "SELECT expires_at FROM monitor_leases WHERE scope=?1",
                [&scope],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(expiry, lease_expiry);
    }

    #[test]
    fn commit_lease_rejects_different_sqlite_database_files() {
        let directory = tempdir().unwrap();
        let paper_path = directory.path().join("paper.db");
        let lease_path = directory.path().join("signature.db");
        let store = SignatureStore::open(&lease_path).unwrap();
        let mut simulator = PaperSimulator::open(&paper_path, &virtual_cash()).unwrap();
        let now_epoch = current_epoch();
        let scope = format!("profile:test:wallet:{COMMIT_TEST_WALLET}");
        let owner = "paper-worker-a";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();

        assert!(matches!(
            simulator.create_order_with_commit_lease(
                automatic_copy_order_request("different-db-copy", now_epoch),
                &lease,
            ),
            Err(PaperSimulatorError::CommitLeaseDatabaseMismatch)
        ));
        assert!(simulator.orders().is_empty());
    }

    #[test]
    fn commit_lease_scope_must_match_source_wallet() {
        let directory = tempdir().unwrap();
        let path = directory.path().join("scope-mismatch.db");
        let store = SignatureStore::open(&path).unwrap();
        let mut simulator = PaperSimulator::open(&path, &virtual_cash()).unwrap();
        let now_epoch = current_epoch();
        let other_wallet = "11111111111111111111111111111112";
        let scope = format!("profile:test:wallet:{other_wallet}");
        let owner = "paper-worker-a";
        assert!(store
            .claim_monitor_lease(&scope, owner, now_epoch, 90)
            .unwrap());
        let lease = PaperCommitLease::new(&store, &scope, owner).unwrap();

        assert!(matches!(
            simulator.create_order_with_commit_lease(
                automatic_copy_order_request("scope-mismatch", now_epoch),
                &lease,
            ),
            Err(PaperSimulatorError::CommitLeaseScopeMismatch)
        ));
        assert!(simulator.orders().is_empty());
    }

    #[test]
    fn failed_provider_does_not_create_a_fill() {
        let mut sim = PaperSimulator::in_memory(&virtual_cash()).unwrap();
        let id = buy_order(&mut sim, "rpc-fail");
        let result = sim
            .execute_order(
                &id,
                Some(&price("TOKEN")),
                now(),
                &ExecutionPolicy::default(),
                false,
            )
            .unwrap();
        assert_eq!(result["status"], "WAITING_FOR_MARKET_DATA");
        assert_eq!(sim.balances()["USD"].to_string(), "100");
    }
}
