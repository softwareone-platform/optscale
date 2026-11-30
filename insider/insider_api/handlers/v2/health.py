import json
import tornado.web

from insider.insider_api.controllers.base import SharedResources


class HealthHandler(tornado.web.RequestHandler):
    """Unauthenticated endpoint for kubernetes readiness/liveness probes.

    It only proves that the IOLoop is serving requests; it does not call
    Mongo or the clouds, so a slow dependency never restarts the pod.
    """

    def initialize(self, config, resources=None):
        self._config = config
        self._resources = (resources if resources is not None
                           else SharedResources(config))

    def get(self):
        """
        ---
        description: |
            Service health for kubernetes probes
            Required permission: none
        summary: Health check
        tags: [health]
        responses:
            200:
                description: Service is alive
                schema:
                    type: object
                    example:
                        status: ok
                        in_flight: 3
                        max_in_flight: 60
        """
        limiter = self._resources.in_flight
        stats = self._resources.cloud_cache.stats
        self.set_header('Content-Type', 'application/json; charset="utf-8"')
        self.set_header('Cache-Control', 'no-store')
        self.write(json.dumps({
            'status': 'ok',
            'in_flight': limiter.count,
            'max_in_flight': limiter.limit,
            'cloud_cache': dict(stats),
        }))
