import io
import json
import os
import ssl
import urllib.request
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import boto3
import pytest

from cdk.service.auth_construct import AuthConstruct
from cdk.service.constants import (
    CONFIGURATION_NAME,
    ENVIRONMENT,
    MANAGERS_GROUP,
    POWER_TOOLS_LOG_LEVEL,
    POWERTOOLS_SERVICE_NAME,
    SERVICE_NAME,
)
from tests.auth_utils import CognitoPool

# The integration tests run against a local AWS Emulator (make emulator-start), never against a real AWS account.
# The Makefile sets the emulator env (AWS_ENDPOINT_URL, its credentials and CA) before pytest starts, because
# DynamoDB clients are created at import time (tests/conftest.py).
EMULATOR_HOSTS = {'127.0.0.1', 'localhost'}


def pytest_sessionstart(session: pytest.Session) -> None:
    endpoint = os.environ.get('AWS_ENDPOINT_URL', '')
    if urlparse(endpoint).hostname not in EMULATOR_HOSTS:
        pytest.exit(
            f'integration tests run only against a local AWS Emulator, AWS_ENDPOINT_URL is {endpoint!r}. '
            'Run them with `make integration` or `make coverage-tests` after `make emulator-start`.',
            returncode=1,
        )
    # the emulator writes its per run credentials and CA when it starts, so without it every test fails with NoCredentialsError
    try:
        context = ssl.create_default_context(cafile=os.environ.get('AWS_CA_BUNDLE'))
        urllib.request.urlopen(f'{endpoint.rstrip("/")}/__admin/health', context=context, timeout=5).close()  # noqa: S310 - the local emulator
    except (OSError, ssl.SSLError) as exc:
        pytest.exit(f'the AWS Emulator is not running at {endpoint} ({exc}). Start it with `make emulator-start`.', returncode=1)


@dataclass(frozen=True)
class EmulatorResources:
    table_name: str
    idempotency_table_name: str


def _create_table(client, name: str, key_names: list[str]) -> None:
    """key_names: the partition key, then the optional sort key (all strings)."""
    key_types = ['HASH', 'RANGE'][: len(key_names)]
    client.create_table(
        TableName=name,
        AttributeDefinitions=[{'AttributeName': key, 'AttributeType': 'S'} for key in key_names],
        KeySchema=[{'AttributeName': key, 'KeyType': key_type} for key, key_type in zip(key_names, key_types, strict=True)],
        BillingMode='PAY_PER_REQUEST',
    )
    client.get_waiter('table_exists').wait(TableName=name, WaiterConfig={'Delay': 1, 'MaxAttempts': 30})


@pytest.fixture(scope='session')
def emulator_resources() -> Iterator[EmulatorResources]:
    """The two DynamoDB tables of cdk/service/api_db_construct.py, with unique names per test session.

    Deletion is asynchronous (as on AWS), so a name can't be reused right after DeleteTable.
    """
    client = boto3.client('dynamodb')
    suffix = uuid.uuid4().hex[:8]
    resources = EmulatorResources(table_name=f'orders-{suffix}', idempotency_table_name=f'idempotency-{suffix}')
    _create_table(client, resources.table_name, ['owner_id', 'id'])
    _create_table(client, resources.idempotency_table_name, ['id'])
    yield resources
    for name in (resources.table_name, resources.idempotency_table_name):
        client.delete_table(TableName=name)


@pytest.fixture(scope='module')
def table_name(emulator_resources: EmulatorResources) -> str:
    return emulator_resources.table_name


SERVICE_DIR = Path(__file__).resolve().parents[2] / 'service'
PRE_TOKEN_HANDLER = 'service.handlers.handle_pre_token_generation.lambda_handler'  # as in cdk/service/auth_construct.py


def _service_code_zip() -> bytes:
    """The service package as a Lambda deployment package (the pre token generation trigger is pure python)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(SERVICE_DIR.rglob('*.py')):
            archive.write(path, path.relative_to(SERVICE_DIR.parent).as_posix())
    return buffer.getvalue()


def _create_pre_token_function(name: str) -> str:
    """The pre token generation trigger of cdk/service/auth_construct.py, with the same runtime and architecture."""
    iam, lambda_client = boto3.client('iam'), boto3.client('lambda')
    assume_role_policy = {
        'Version': '2012-10-17',
        'Statement': [{'Effect': 'Allow', 'Principal': {'Service': 'lambda.amazonaws.com'}, 'Action': 'sts:AssumeRole'}],
    }
    role_arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(assume_role_policy))['Role']['Arn']
    function_arn = lambda_client.create_function(
        FunctionName=name,
        Runtime=AuthConstruct.LAMBDA_RUNTIME.name,
        Architectures=[AuthConstruct.LAMBDA_ARCHITECTURE.name],
        Role=role_arn,
        Handler=PRE_TOKEN_HANDLER,
        Code={'ZipFile': _service_code_zip()},
        Timeout=5,  # Cognito waits at most 5 seconds for a trigger
    )['FunctionArn']
    lambda_client.get_waiter('function_active_v2').wait(FunctionName=name)
    return function_arn


@pytest.fixture(scope='session')
def cognito_pool() -> Iterator[CognitoPool]:
    """The user pool of cdk/service/auth_construct.py, in the emulator: the real pre token generation (V2) trigger,
    the app client and the managers group. The user fixtures of tests/conftest.py sign in to it with the admin API
    (as in the e2e tests), so the handlers verify access tokens issued by Cognito and shaped by the trigger.
    """
    cognito, lambda_client, iam = boto3.client('cognito-idp'), boto3.client('lambda'), boto3.client('iam')
    name = f'orders-pre-token-{uuid.uuid4().hex[:8]}'
    function_arn = _create_pre_token_function(name)
    user_pool = cognito.create_user_pool(
        PoolName=name,
        UserPoolTier='ESSENTIALS',  # access token customization (pre token generation V2) needs Essentials or Plus
        AdminCreateUserConfig={'AllowAdminCreateUserOnly': True},
        Policies={
            'PasswordPolicy': {
                'MinimumLength': 12,
                'RequireLowercase': True,
                'RequireUppercase': True,
                'RequireNumbers': True,
                'RequireSymbols': True,
            }
        },
        LambdaConfig={'PreTokenGenerationConfig': {'LambdaVersion': 'V2_0', 'LambdaArn': function_arn}},
    )['UserPool']
    lambda_client.add_permission(
        FunctionName=name,
        StatementId='cognito-pre-token-generation',
        Action='lambda:InvokeFunction',
        Principal='cognito-idp.amazonaws.com',
        SourceArn=user_pool['Arn'],
    )
    client_id = cognito.create_user_pool_client(
        UserPoolId=user_pool['Id'],
        ClientName=name,
        GenerateSecret=False,
        ExplicitAuthFlows=['ALLOW_ADMIN_USER_PASSWORD_AUTH', 'ALLOW_REFRESH_TOKEN_AUTH'],
        PreventUserExistenceErrors='ENABLED',
        EnableTokenRevocation=True,
    )['UserPoolClient']['ClientId']
    cognito.create_group(UserPoolId=user_pool['Id'], GroupName=MANAGERS_GROUP)
    yield CognitoPool(user_pool_id=user_pool['Id'], client_id=client_id)
    cognito.delete_user_pool(UserPoolId=user_pool['Id'])
    lambda_client.delete_function(FunctionName=name)
    iam.delete_role(RoleName=name)


@pytest.fixture(scope='session')
def cognito_jwks(cognito_pool: CognitoPool) -> str:
    """The user pool public keys (JWKS), from the emulator.

    The issuer in the tokens is the AWS URL (https://cognito-idp.<region>.amazonaws.com/<pool id>), which the emulator
    does not serve, so the JWKS is read from the emulator endpoint and passed to the handlers in COGNITO_JWKS,
    the same variable the LIST function uses in production.
    """
    url = f'{os.environ["AWS_ENDPOINT_URL"].rstrip("/")}/{cognito_pool.user_pool_id}/.well-known/jwks.json'
    context = ssl.create_default_context(cafile=os.environ.get('AWS_CA_BUNDLE'))
    with urllib.request.urlopen(url, context=context, timeout=10) as response:  # noqa: S310 - the local emulator endpoint
        return response.read().decode()


@pytest.fixture(scope='module', autouse=True)
def init(table_name, emulator_resources, cognito_pool, cognito_jwks):
    os.environ[POWERTOOLS_SERVICE_NAME] = SERVICE_NAME
    os.environ[POWER_TOOLS_LOG_LEVEL] = 'DEBUG'
    os.environ['REST_API'] = 'https://www.ranthebuilder.cloud/api'
    os.environ['ROLE_ARN'] = 'arn:partition:service:region:account-id:resource-type:resource-id'
    os.environ['CONFIGURATION_APP'] = SERVICE_NAME
    os.environ['CONFIGURATION_ENV'] = ENVIRONMENT
    os.environ['CONFIGURATION_NAME'] = CONFIGURATION_NAME
    os.environ['CONFIGURATION_MAX_AGE_MINUTES'] = '5'
    os.environ['AWS_DEFAULT_REGION'] = 'us-east-1'  # used for appconfig mocked boto calls
    os.environ['TABLE_NAME'] = table_name
    os.environ['IDEMPOTENCY_TABLE_NAME'] = emulator_resources.idempotency_table_name
    # the handlers verify the access tokens of the emulator user pool with their real JWTVerifier
    os.environ['COGNITO_USER_POOL_ID'] = cognito_pool.user_pool_id
    os.environ['COGNITO_CLIENT_ID'] = cognito_pool.client_id
    os.environ['COGNITO_JWKS'] = cognito_jwks
