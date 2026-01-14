from dataclasses import dataclass
from datetime import datetime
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
    created_at: datetime
    updated_at: datetime
    permissions: Optional[List[str]] = None  # List of permission keys
    
    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'display_name': self.display_name,
            'description': self.description,
            'is_predefined': self.is_predefined,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if isinstance(self.created_at, datetime) else self.created_at,
            'updated_at': self.updated_at.isoformat() if isinstance(self.updated_at, datetime) else self.updated_at,
            'permissions': self.permissions or []
        }


@dataclass
class RolePermission:
    """Permission assignment for a role"""
    id: int
    role_id: int
    permission_key: str
    is_granted: bool
    created_at: datetime
    
    def to_dict(self):
        return {
            'id': self.id,
            'role_id': self.role_id,
            'permission_key': self.permission_key,
            'is_granted': self.is_granted,
            'created_at': self.created_at.isoformat() if isinstance(self.created_at, datetime) else self.created_at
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
        key='configure_network',
        label='Configure network settings',
        description='Modify network and connectivity settings',
        category='Administration'
    ),
]
