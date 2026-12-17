# Learning API

Learning itself (experiences, knowledge, governance and retrieval) is
[LearnWeave's API](https://pypi.org/project/learnweave/). Feedback Manager
provides the bridge that feeds it and the injectors that consume it.

## Bridge

::: feedback_manager.learning.bridge

## Scope

::: feedback_manager.learning.scope

## Mapping feedback to experiences

::: feedback_manager.learning.mapping

## Change feeds

::: feedback_manager.contracts.changes

## Consuming learned knowledge

`LearnedContextInjector`, `TextContextInjector` and `LangChainContextInjector`
render retrieved knowledge for an agent, and `ExperienceCallbackHandler`
records LangChain and LangGraph runs as LearnWeave experiences. They are
documented with the other [integrations](integrations.md).
