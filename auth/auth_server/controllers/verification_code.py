import logging
from datetime import timedelta
from sqlalchemy import and_, exists, func
from sqlalchemy.exc import IntegrityError
from auth.auth_server.controllers.base import BaseController
from auth.auth_server.models.models import VerificationCode
from auth.auth_server.controllers.base_async import BaseAsyncControllerWrapper
from auth.auth_server.exceptions import Err
from auth.auth_server.models.models import User
from auth.auth_server.utils import get_digest
from tools.optscale_exceptions.common_exc import (WrongArgumentsException,
                                                  ForbiddenException)
from tools.optscale_time import utcnow

LOG = logging.getLogger(__name__)
VERIFICATION_CODE_LIFETIME_MIN = 15
GENERATION_THRESHOLD_MIN = 1
# codes generated for an email per period, invalidated ones included: with
# MAX_VERIFICATION_CODE_ATTEMPTS it bounds the guesses per hour (MPT-29712)
GENERATION_LIMITS = (
    (timedelta(hours=1), 3),
    (timedelta(days=1), 10),
)


class VerificationCodeController(BaseController):
    def _get_model_type(self):
        return VerificationCode

    def _check_user(self, email):
        # the user row is locked until commit / rollback: requests for the
        # same email are serialized, so they cannot pass the generation
        # limits together (MPT-29712)
        user = self.session.query(User).filter(
            and_(
                User.email == email,
                User.deleted.is_(False)
            )
        ).with_for_update().one_or_none()
        if not user:
            raise WrongArgumentsException(Err.OA0037, [])
        return user

    def _check_input(self, **input_):
        email = input_.get('email')
        if not email:
            raise WrongArgumentsException(Err.OA0032, ['email'])
        verification_code = input_.get('code')
        if not verification_code:
            raise WrongArgumentsException(Err.OA0032, ['code'])
        user = self._check_user(email)
        self._check_generation_timeout(email)
        return user

    def _check_generation_timeout(self, email):
        model = self._get_model_type()
        timeout = utcnow() - timedelta(
            minutes=GENERATION_THRESHOLD_MIN)
        code_exists = self.session.query(exists().where(and_(
            model.email == email,
            model.created_at >= int(timeout.timestamp())
        ))).scalar()
        if code_exists:
            raise ForbiddenException(Err.OA0072, [])
        self._check_generation_limits(email)

    def _check_generation_limits(self, email):
        model = self._get_model_type()
        now = utcnow()
        for period, limit in GENERATION_LIMITS:
            since = int((now - period).timestamp())
            generated = self.session.query(func.count(model.id)).filter(
                model.email == email,
                model.created_at >= since
            ).scalar()
            if generated >= limit:
                LOG.warning('Verification code limit (%s per %s) reached '
                            'for %s', limit, period, email)
                raise ForbiddenException(Err.OA0093, [])

    def create(self, **kwargs):
        self.check_create_restrictions(**kwargs)
        try:
            self._check_input(**kwargs)
            return self.create_verification_code(**kwargs)
        except Exception:
            # release the user row lock taken by _check_user
            self.session.rollback()
            raise

    def _invalidate_verification_codes(self, email, deleted_at):
        model = self._get_model_type()
        self.session.query(model).filter(
            model.email == email,
            model.deleted.is_(False)
        ).update({
            model.deleted_at: deleted_at
        })

    def create_verification_code(self, email, code):
        model_type = self._get_model_type()
        LOG.info("Creating %s for %s", model_type.__name__, email)
        now = utcnow()
        now_ts = int(now.timestamp())
        params = {
            'email': email,
            'created_at': now_ts,
            'valid_until': now + timedelta(
                minutes=VERIFICATION_CODE_LIFETIME_MIN),
            'code': get_digest(str(code)),
        }
        verification_code = model_type(**params)
        self._invalidate_verification_codes(email, now_ts)
        self.session.add(verification_code)
        try:
            self.session.commit()
        except IntegrityError as ex:
            raise WrongArgumentsException(Err.OA0061, [str(ex)])
        return verification_code


class VerificationCodeAsyncController(BaseAsyncControllerWrapper):
    def _get_controller_class(self):
        return VerificationCodeController
