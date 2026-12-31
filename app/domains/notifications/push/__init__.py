"""Web Push notifications (VAPID + pywebpush).

Sous-package du domaine notifications. Isolé pour :
  - garder le service in-app (``broadcast_notifications``) indépendant ;
  - désactiver tout le canal via ``settings.push_enabled`` sans toucher
    aux routes existantes.
"""
