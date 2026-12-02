# Capybara Labs: project abstract

The team's original abstract, milestones, requirements, risks and the prompt used to design
the architecture, from the start of the project. Wording unchanged, typos included; only the
indentation is turned into Markdown. The architecture prompt repeats the abstract, requirements
and risks, as the original does. What was built is in [architecture.md](architecture.md); how
it is graded is in [course-rubric.md](course-rubric.md).

## Abstract

Communication between companies with multiple departments and teams is hard and slow. Each department/team has their own data sources (Tickets, Docs, Slack messages, their own agent like OpenClaw etc). If management wants information about any of the departments/teams they have no way aside from emailing them. Further you can’t just expose entire DBs of a particular department. This project will streamline the process of accessing information between departments/teams by retrieving data from a company database. Our project is for managers and cross-functional teams who need fast answers from across the organization, and for the departments that need to keep control of their own data.

We will build two main components. The first component would be a central chatbot that answers questions using retrieval-augmented generation over company documents. However, certain security privileges will be given so that certain departments cannot access documents that should not be seen by that department. Meaning that, there will be only documents that are approved for general disclosure. The second component we will build is a sem-permeable interface layer that connects each team’s private data sources to the central agent, exposing only what pre-set privileges allow

When a user asks a question, the central agent breaks it down into smaller questions that get routed to a shared document index, or to the relevant department data pool (documents, chat logs, tickets, etc.). Then it checks the user’s permissions against the department policies to see what they can access. The agent then pulls the relevant information and pools it into a single answer, while citing its sources. There is also an event added to the log showing who accessed what information for auditing purposes.

Our demo will use a mock company with two departments, a ticketing system, and a Discord server which represents a company’s Slack channel. We will demonstrate how roles will make the answers differ based on each user’s privileges. We will also show an admin view to show the audit log and the policy rules that department owners control.

## Project Milestones

- 10/07 Abstract Presentation
- 10/07 Complete the design of system architecture
- 10/28 AI RAG System, Set up Chatbot, Set up a User Privilege handling system, Set up Backend
- 11/4 MVP: 1 Department end-to-end
- 11/11 Set up Multiple Teams
- 11/25 Set up more advanced securities, Different types of documents within database (messages)
- 12/2 Fix up all bugs and make slideshow, record demo video for slides
- 12/02 Final Project Due + Demo

## Project Requirements

- Working web application with backend, database, and UI
- CI/CD pipeline for development and deployment
- Systems for ingesting and organizing pools of data from multiple departmental sources such as documents, messaging systems, tickets, and databases
- A RAG system that is able to retrieve info from a pool of data sources
- A system for handling user privileges and context/source access and isolation
- Central chatbot capable of answering questions using authorized company context

## Risks

- Mishandling the user privileges system and ending up with context leakage or unwanted context exposure.
- Incorrect data ingestion & collection could associate information with the wrong team or permission group.
- Quality or correctness of the retrieved information might affect output quality.
- The AI may generate inaccurate responses even when the retrieved information is correct.

## Architectural Design Prompt

You are an expert system architect and data scientist, read through this project abstraction and review it for weak points, possibly improvements, or unrealistic goals. Then create the architecture for implementation, don't write any code.

Focus on:

- Simplicity
- Modularity
- Completeness

Tech Stack Preferences:

- No Node / Java
- Prefer Python over other languages
- When selecting tools/libraries, prefer stability over new features

Communication between companies with multiple departments and teams is hard and slow. Each department/team has their own data sources (Tickets, Docs, Slack messages (we will be using discord in our use case), their own agent like OpenClaw etc). If management wants information about any of the departments/teams they have no way aside from emailing them. Further you can’t just expose entire DBs of a particular department. This project will streamline the process of accessing information between departments/teams by retrieving data from a company database. Our project is for managers and cross-functional teams who need fast answers from across the organization, and for the departments that need to keep control of their own data.

We will build two main components. The first component would be a central chatbot that answers questions using retrieval-augmented generation over company documents. However, certain security privileges will be given so that certain departments cannot access documents that should not be seen by that department. Meaning that, there will be only documents that are approved for general disclosure. The second component we will build is a sem-permeable interface layer that connects each team’s private data sources to the central agent, exposing only what pre-set privileges allow

When a user asks a question, the central agent breaks it down into smaller questions that get routed to a shared document index, or to the relevant department data pool (documents, chat logs, tickets, etc.). Then it checks the user’s permissions against the department policies to see what they can access. The agent then pulls the relevant information and pools it into a single answer, while citing its sources. There is also an event added to the log showing who accessed what information for auditing purposes.

Our demo will use a mock company with two departments, a ticketing system, and a Discord server which represents a company’s Slack channel. We will demonstrate how roles will make the answers differ based on each user’s privileges. We will also show an admin view to show the audit log and the policy rules that department owners control.

### Project Requirements

- Working web application with backend, database, and UI
- CI/CD pipeline for development and deployment
- Systems for ingesting and organizing pools of data from multiple departmental sources such as documents, messaging systems, tickets, and databases
- A RAG system that is able to retrieve info from a pool of data sources
- A system for handling user privileges and context/source access and isolation
- Central chatbot capable of answering questions using authorized company context

### Risks

- Mishandling the user privileges system and ending up with context leakage or unwanted context exposure.
- Incorrect data ingestion & collection could associate information with the wrong team or permission group.
- Quality or correctness of the retrieved information might affect output quality.
- The AI may generate inaccurate responses even when the retrieved information is correct.
