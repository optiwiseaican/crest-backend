from dataclasses import dataclass
from typing import List, Optional


@dataclass
class Role:
    """Role model representing a user role with permissions"""
    id: int
    name: str
    display_name: str
    description: Optional[str]
    is_predefined: bool
    is_active: bool
    created_at: Optional[str]  # local time, as stored in SQLite
    updated_at: Optional[str]
    permissions: Optional[List[str]] = None  # List of permission keys
    
    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'display_name': self.display_name,
            'description': self.description,
            'is_predefined': self.is_predefined,
            'is_active': self.is_active,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
            'permissions': self.permissions or []
        }


@dataclass
class Permission:
    """Permission definition"""
    key: str
    label: str
    description: str
    category: str
    
    def to_dict(self):
        return {
            'key': self.key,
            'label': self.label,
            'description': self.description,
            'category': self.category
        }


# Available permissions with labels and descriptions
AVAILABLE_PERMISSIONS = [
    # Data Access (View)
    Permission(
        key='view_live_data',
        label='View live pH readings',
        description='View real-time sensor data',
        category='Data Access'
    ),
    Permission(
        key='view_historical_data',
        label='View historical data & charts',
        description='Access historical sensor data and charts',
        category='Data Access'
    ),
    Permission(
        key='view_device_status',
        label='View device status & alerts',
        description='View device connection status and alerts',
        category='Data Access'
    ),
    Permission(
        key='view_calibration_reports',
        label='View calibration reports',
        description='Access calibration history and reports',
        category='Data Access'
    ),
    Permission(
        key='view_audit_trail',
        label='View audit trail',
        description='View system audit logs',
        category='Data Access'
    ),
    Permission(
        key='view_sensor_details',
        label='View sensor details',
        description='Access detailed sensor information and metrics',
        category='Data Access'
    ),
    Permission(
        key='view_alert_history',
        label='View alert history',
        description='Access historical alert records',
        category='Data Access'
    ),
    
    # Operations (Actions)
    Permission(
        key='perform_calibration',
        label='Perform calibration',
        description='Execute sensor calibration procedures',
        category='Operations'
    ),
    Permission(
        key='add_sample_metadata',
        label='Add sample metadata (ID, batch no)',
        description='Add and edit sample information',
        category='Operations'
    ),
    Permission(
        key='export_data',
        label='Export data (CSV / PDF)',
        description='Export sensor data and reports',
        category='Operations'
    ),
    Permission(
        key='reconnect_sensor',
        label='Reconnect sensor',
        description='Manage sensor connections',
        category='Operations'
    ),
    Permission(
        key='acknowledge_alerts',
        label='Acknowledge alerts',
        description='Acknowledge and manage system alerts',
        category='Operations'
    ),
    Permission(
        key='print_reports',
        label='Print calibration report',
        description='Print calibration and data reports',
        category='Operations'
    ),
    Permission(
        key='create_manual_logs',
        label='Create manual logs',
        description='Manually create data log entries',
        category='Operations'
    ),
    Permission(
        key='delete_logs',
        label='Delete logs',
        description='Delete historical data logs',
        category='Operations'
    ),
    Permission(
        key='edit_sensor_settings',
        label='Edit sensor settings',
        description='Modify sensor configuration and parameters',
        category='Operations'
    ),
    Permission(
        key='configure_alerts',
        label='Configure alerts',
        description='Set up and modify alert thresholds and rules',
        category='Operations'
    ),
    
    # Administration
    Permission(
        key='manage_users',
        label='Add / edit / disable users',
        description='Manage user accounts',
        category='Administration'
    ),
    Permission(
        key='assign_roles',
        label='Assign roles & permissions',
        description='Assign roles to users and manage permissions',
        category='Administration'
    ),
    Permission(
        key='configure_device',
        label='Configure device settings',
        description='Modify device configuration',
        category='Administration'
    ),
    Permission(
        key='firmware_update',
        label='Firmware / software update',
        description='Update device firmware and software',
        category='Administration'
    ),
    Permission(
        key='manage_roles',
        label='Manage roles',
        description='Create, edit, and delete user roles',
        category='Administration'
    ),
    Permission(
        key='view_system_logs',
        label='View system logs',
        description='Access system-level logs and diagnostics',
        category='Administration'
    ),
    Permission(
        key='backup_restore_data',
        label='Backup / restore data',
        description='Perform database backup and restore operations',
        category='Administration'
    ),
    Permission(
        key='manage_probes',
        label='Manage probes',
        description='Register, edit, activate, restrict and deactivate probes',
        category='Operations'
    ),
    Permission(
        key='retire_probes',
        label='Retire probes',
        description='Take a probe out of service permanently',
        category='Administration'
    ),
    Permission(
        key='override_probe_restriction',
        label='Override probe expiry',
        description='Use an expired probe for the current session after giving a reason',
        category='Administration'
    ),
    Permission(
        key='file_manager_view',
        label='View managed files',
        description='List and inspect stored reports and exports',
        category='File Manager'
    ),
    Permission(
        key='file_manager_download',
        label='Download managed files',
        description='Take a copy of a stored report or export',
        category='File Manager'
    ),
    Permission(
        key='file_manager_manage',
        label='Archive / restore / delete files',
        description='Change the status of stored reports and exports',
        category='File Manager'
    ),
    Permission(
        key='audit_trail_view_all',
        label='View the full audit trail',
        description='Read, verify and review every user\'s audit records',
        category='Administration'
    ),
    # Electronic signatures
    Permission(
        key='esign_prepare',
        label='Sign as Prepared By',
        description='Submit a record for review with an electronic signature',
        category='Electronic Signature'
    ),
    Permission(
        key='esign_review',
        label='Sign as Checked/Reviewed By',
        description='Review a prepared record with an electronic signature',
        category='Electronic Signature'
    ),
    Permission(
        key='esign_approve',
        label='Sign as Approved By',
        description='Approve a reviewed record with an electronic signature',
        category='Electronic Signature'
    ),
    Permission(
        key='esign_reject',
        label='Sign as Rejected By',
        description='Reject a prepared or reviewed record with an electronic signature',
        category='Electronic Signature'
    ),
    Permission(
        key='esign_configure',
        label='Configure signature workflow',
        description='Change electronic signature workflow rules',
        category='Electronic Signature'
    ),
    Permission(
        key='configure_network',
        label='Configure network settings',
        description='Modify network and connectivity settings',
        category='Administration'
    ),
]
