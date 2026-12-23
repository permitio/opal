<p  align="center">
 <img src="https://github.com/permitio/opal/assets/4082578/4e21f85f-30ab-43e2-92de-b82f78888c71" height=170 alt="opal" border="0" />
</p>
<h1 align="center">
⚡OPAL⚡
</h1>

<h2 align="center">
Open Policy Administration Layer
</h2>

<p align="center">
  <a href="https://github.com/permitio/opal/actions/workflows/tests.yml?query=branch%3Amaster"><img src="https://github.com/permitio/opal/actions/workflows/tests.yml/badge.svg?branch=master" alt="Tests"></a>
  <a href="https://pypi.org/project/opal-server/"><img src="https://img.shields.io/pypi/v/opal-server?label=opal-server&color=31C654" alt="opal-server on PyPI"></a>
  <a href="https://pypi.org/project/opal-client/"><img src="https://img.shields.io/pypi/v/opal-client?label=opal-client&color=31C654" alt="opal-client on PyPI"></a>
  <a href="https://pepy.tech/projects/opal-client"><img src="https://img.shields.io/pepy/dt/opal-client?label=downloads&color=blue" alt="Downloads"></a>
  <a href="https://hub.docker.com/r/permitio/opal-client"><img src="https://img.shields.io/docker/pulls/permitio/opal-client?label=docker%20pulls&color=blue" alt="Docker pulls"></a>
  <a href="https://bit.ly/permit-slack"><img src="https://img.shields.io/badge/Slack-community-4A154B?logo=slack&logoColor=white" alt="Join our Slack"></a>
  <a href="https://x.com/permit_io"><img src="https://img.shields.io/badge/follow-%40permit__io-000000?logo=x&logoColor=white" alt="Follow @permit_io on X"></a>
</p>

## 🎉 OPAL 0.10 is out

OPAL 0.10 makes the secure settings the default, catches up on missed updates without a restart, and limits the size and time of updates, policy bundles and git operations.

- 📝 &nbsp; [Changelog](https://github.com/permitio/opal/releases/tag/0.10.0): what is new, changed and fixed in 0.10.0
- 📖 &nbsp; [Release notes](https://docs.opal.ac/release-updates#opal---0100): every change in detail, with the setting that keeps the 0.9 behavior

**Upgrading from 0.9?** 0.10 has breaking changes. Read [Before you upgrade](https://docs.opal.ac/release-updates#before-you-upgrade) first.

## What is OPAL?

OPAL is an administration layer for Policy Engines such as <a target="_blank" href="https://www.openpolicyagent.org/">Open Policy Agent (OPA)</a>, and <a target="_blank" href="https://github.com/permitio/cedar-agent">AWS' Cedar Agent</a> detecting changes to both policy and policy data in realtime and pushing live updates to your agents. OPAL brings open-policy up to the speed needed by live applications.

As your app's data state changes (whether it's via your APIs, DBs, git, S3 or 3rd-party SaaS services), OPAL will make sure your services are always in sync with the authorization data and policy they need (and only those they need).

Check out OPAL's main site at <a target="_blank" href="https://opal.ac">OPAL.ac</a>

## OPAL Use Cases

OPAL is the easiest way to keep your solution's authorization layer up-to-date in realtime. It aggregates policy and data from across the field and integrates them seamlessly into the authorization layer, and is microservices and cloud-native.

Here are some of the main use cases for using OPAL:
* **End-to-End [Fine-Grained Authorization](https://www.permit.io/blog/what-is-fine-grained-authorization-fga) service** that can be used with any policy language or data store
* [Google-Zanzibar](https://www.permit.io/blog/what-is-google-zanzibar) support for Policy as Code engines such as OPA and AWS Cedar
* Streamline permissions in microservice architectures using [centralized policy configuration with decentralized data](https://www.permit.io/blog/best-practices-for-implementing-hybrid-cloud-security) sources and policy engines
* Manage and automate the deployment of multiple Open Policy Agent engines in a Cloud-Native environment

<img src="https://github.com/permitio/opal/assets/4082578/99d3dd95-a7ff-45c2-805e-3d533f8b1e8c" alt="simplified" border="0">

OPAL  uses a client-server stateless architecture. OPAL-Servers publish policy and data updates over a lightweight (websocket) PubSub Channel, which OPAL-clients subscribe to via topics. Upon updates, each client fetches data directly (from the source) to load it into its managed Policy Engine instance.


### OPA + OPAL == 💜

While OPA (Open Policy Agent) decouples policy from code in a highly-performant and elegant way, the challenge of keeping policy agents up-to-date remains.
This is especially true in applications, where each user interaction or API call may affect access-control decisions.
OPAL runs in the background, supercharging policy agents and keeping them in sync with events in real time.

### AWS Cedar + OPAL == 💪

Cedar is a very powerful policy language, which powers AWS' AVP (Amazon Verified Permissions) - but what if you want to enjoy the power of Cedar on another cloud, locally, or on premise?
This is where [Cedar-Agent](https://github.com/permitio/cedar-agent) and OPAL come in.

This [video](https://youtu.be/tG8jrdcc7Zo) briefly explains OPAL and how it works with OPA, and a deeper dive into it at [this OWASP DevSlop talk](https://www.youtube.com/watch?v=1_Iz0tRQCH4).

## Who's Using OPAL?
OPAL is being used as the core engine of Permit.io Authorization Service and serves in production:
* \> 10,000 policy engines deployment
* \> 100,000 policy changes and data synchronizations every day
* \> 10,000,000 authorization checks every day

Besides Permit, OPAL is being used in Production in **Tesla**, **Walmart**, **The NBA**, **Intel**, **Cisco**, **Live-Oak Bank**, and thousands of other development teams and companies of all sizes.

## Documentation

- 📃 &nbsp; [Full documentation is available here](https://docs.opal.ac)
- 💡 &nbsp; [Intro to OPAL](https://docs.opal.ac/getting-started/intro)
- 🚀 &nbsp; Getting Started:

  OPAL is available both as **python packages** with a built-in CLI as well as pre-built **docker images** ready-to-go.

  - [Play with a live playground environment in docker-compose](https://docs.opal.ac/getting-started/quickstart/opal-playground/overview)
  <!-- - this tutorial is great for learning about OPAL core features and see what OPAL can do for you. -->
  - [Try the getting started guide for containers](https://docs.opal.ac/getting-started/running-opal/overview)
  <!-- - this tutorial will show you how to configure OPAL to your specific needs and run the official docker containers locally or in production. -->

  - [Deploy OPAL to Kubernetes with Helm](https://docs.opal.ac/tutorials/helm-chart-for-kubernetes/)

- A video demo of OPAL is available [here](https://www.youtube.com/watch?v=IkR6EGY3QfM)

- You can also check out this webinar and Q&A about OPAL [on our YouTube channel](https://www.youtube.com/watch?v=A5adHlkmdC0&t=1s)
  <br>

- 💪 &nbsp; TL;DR - This one command will download and run a working configuration of OPAL server and OPAL client on your machine:

```
curl -L https://raw.githubusercontent.com/permitio/opal/master/docker/docker-compose-example.yml \
> docker-compose.yml && docker compose up
```

<p>
  <a href="https://asciinema.org/a/409288" target="_blank">
    <img src="https://asciinema.org/a/409288.svg" />
  </a>
</p>

- 🧠 &nbsp; "How-To"s

  - [How to get started with OPAL (Packages and CLI)](https://docs.opal.ac/getting-started/running-opal/as-python-package/overview)

  - [How to get started with OPAL (Container Images)](https://docs.opal.ac/getting-started/running-opal/overview)

  - [How to trigger Data Updates via OPAL](https://docs.opal.ac/tutorials/trigger_data_updates)

  - [How to extend OPAL to fetch data from your sources with FetchProviders](https://docs.opal.ac/tutorials/write_your_own_fetch_provider)

  - [How to configure OPAL (basic concepts)](https://docs.opal.ac/getting-started/configuration)

  - [How to Use OPAL with Cedar in a Multi-Language Project](https://www.permit.io/blog/scaling-authorization-with-cedar-and-opal)

- 🎨 &nbsp; [Key concepts and design](https://docs.opal.ac/overview/design)
- 🏗️ &nbsp; [Architecture](https://docs.opal.ac/overview/architecture)
<br>

📖 For further reading, check out our [Blog](https://io.permit.io/opal-readme-blog)

## Community

 We would love to chat with you about OPAL. [Join our Slack community](https://io.permit.io/opal-readme-slack) to chat about authorization, open-source, realtime communication, tech, or anything else!

You can raise questions and ask for features to be added to the road-map in our [**Github discussions**](https://github.com/permitio/opal/discussions), report issues in [**Github issues**](https://github.com/permitio/opal/issues)
</br>
</br>
If you like our project, please consider giving us a ⭐️
</br>

[![Button][join-slack-link]][badge-slack-link] </br> [![Button][follow-twitter-link]][badge-twitter-link]

## Quick start

OPAL needs Python 3.14 for the packages, and Docker for the images. From a checkout, with
[uv](https://docs.astral.sh/uv/) 0.13.4 or later:

```bash
uv sync --locked                  # install the three packages and the development tools
uv run --locked opal-server --help
uv run --locked opal-client --help
uv run --locked pytest            # run the unit tests
```

The images are built with `docker build -t permitio/opal-server --target server -f docker/Dockerfile .`
and the same with `--target client` and `permitio/opal-client`. See
[CONTRIBUTING.md](CONTRIBUTING.md#development) for the full setup.

## Contributing to OPAL

We would love for you to contribute to this project and help make it even better than it is today! 💎

As a contributor, here are the guidelines we would like you to follow:
 - [Code of Conduct](CODE_OF_CONDUCT.md)
 - [Question or Problem?](CONTRIBUTING.md#question)
 - [Issues and Bugs](CONTRIBUTING.md#issue)
 - [Feature Requests](CONTRIBUTING.md#feature)
 - [Development Guidelines](CONTRIBUTING.md#development)

[join-slack-link]: https://i.ibb.co/wzrGHQL/Group-749.png
[badge-slack-link]: https://io.permit.io/join_community
[follow-twitter-link]: https://i.ibb.co/k4x55Lr/Group-750.png
[badge-twitter-link]: https://twitter.com/opal_ac

## There's more!

- Check out [OPToggles](https://github.com/permitio/OPToggles), which enables you to create user targeted feature flags/toggles based on Open Policy managed authorization rules!
- Check out [Cedar-Agent](https://github.com/permitio/cedar-agent), the easiest way to deploy & run AWS Cedar.
