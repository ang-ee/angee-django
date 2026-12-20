import { graphql } from "@angee/gql/operator";

export const WorkerServices = graphql(`
  subscription WorkerServices {
    services { name status outcome restarts }
  }
`);

export const WorkerLatestJobRun = graphql(`
  query WorkerLatestJobRun {
    latestJobRun { id rootJob status currentStep startedAt }
  }
`);
